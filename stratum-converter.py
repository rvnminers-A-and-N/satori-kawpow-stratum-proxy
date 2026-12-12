import asyncio
from copy import deepcopy
import json
import time
import sys
import os
import urllib.parse

import base58
import sha3

from aiohttp import ClientSession
from aiorpcx import (
    RPCSession,
    JSONRPCConnection,
    JSONRPCAutoDetect,
    Request,
    serve_rs,
    handler_invocation,
    RPCError,
    TaskGroup,
    JSONRPCv1,
)

from functools import partial
from hashlib import sha256
from typing import Set, List, Optional
from datetime import datetime


# Per-chain settings. "devnet" (the 7th argument) selects the test prefixes: Satori's devnet, or the
# testnet/regtest of Ravencoin and Evrmore.
CHAINS = {
    #        address prefixes (P2PKH, P2SH)            epoch   fallback dev fund (address, share) if the node names none
    "sat": {"main": (63, 125), "test": (45, 107), "epoch": 7500,
            "devfund": {"main": ("sTr1PJGSuYUG3PM5SGUquUF3BEfKNVDkr7", 0.4), "test": ("kSTr1HBU9BV852BxH9gyVa7X1J2P2BYPav", 0.4)}},
    "evr": {"main": (33, 92), "test": (111, 196), "epoch": 12000, "devfund": None},
    "rvn": {"main": (60, 122), "test": (111, 196), "epoch": 7500, "devfund": None},
}
CHAIN = "sat"
KAWPOW_EPOCH_LENGTH = CHAINS[CHAIN]["epoch"]
hashratedict = {}

def var_int(i: int) -> bytes:
    # https://en.bitcoin.it/wiki/Protocol_specification#Variable_length_integer
    # https://github.com/bitcoin/bitcoin/blob/efe1ee0d8d7f82150789f1f6840f139289628a2b/src/serialize.h#L247
    # "CompactSize"
    assert i >= 0, i
    if i < 0xFD:
        return i.to_bytes(1, "little")
    elif i <= 0xFFFF:
        return b"\xfd" + i.to_bytes(2, "little")
    elif i <= 0xFFFFFFFF:
        return b"\xfe" + i.to_bytes(4, "little")
    else:
        return b"\xff" + i.to_bytes(8, "little")

def op_push(i: int) -> bytes:
    if i < 0x4C:
        return i.to_bytes(1, "little")
    elif i <= 0xFF:
        return b"\x4c" + i.to_bytes(1, "little")
    elif i <= 0xFFFF:
        return b"\x4d" + i.to_bytes(2, "little")
    else:
        return b"\x4e" + i.to_bytes(4, "little")


def address_script(address: str, devnet: bool) -> bytes:
    """Output script for a base58 address of the selected chain (P2PKH or P2SH)."""
    decoded = base58.b58decode_check(address)
    p2pkh, p2sh = CHAINS[CHAIN]["test" if devnet else "main"]
    if decoded[0] == p2pkh:
        return b"\x76\xa9\x14" + decoded[1:] + b"\x88\xac"
    if decoded[0] == p2sh:
        return b"\xa9\x14" + decoded[1:] + b"\x87"
    raise ValueError(f"{address} is not a {CHAIN} address")


def tx_out(value: int, script: bytes) -> bytes:
    return value.to_bytes(8, "little") + var_int(len(script)) + script


def dsha256(b):
    return sha256(sha256(b).digest()).digest()

def devfund_outputs(devfund) -> List:
    """The outputs of a template's `devfund` object (dev_fund, BIP9 bit 22 on Ravencoin and Evrmore) as
    (value, script) pairs.

    The node resolves the payee list for the template's height: in "split" mode every payee gets its share (the
    rounding remainder is already in the first payee's amount), in "rotation" mode the one payee whose turn it is gets
    all of it. Each is paid to its exact script. A list that can't be read raises: its block would be bad-cb-devfund.
    """
    mode = devfund.get("mode")
    outs = devfund.get("outputs") or []
    if mode not in ("split", "rotation"):
        raise ValueError(f"devfund mode {mode!r} is not split or rotation")
    if not outs or (mode == "rotation" and len(outs) != 1):
        raise ValueError(f"devfund in {mode} mode with {len(outs)} outputs")
    result = []
    for o in outs:
        script = bytes.fromhex(o["script"])
        amount = int(o["amount"])
        if not script or amount < 0:
            raise ValueError(f"devfund output {o!r}")
        result.append((amount, script))
    if sum(v for v, _ in result) != int(devfund["amount"]):
        raise ValueError(f"devfund outputs do not add up to its amount {devfund['amount']}")
    return result


def required_outputs(result, devnet: bool, coinbase_sats: int) -> List:
    """The dev fund outputs the coinbase must make out of coinbasevalue, as (value, script) pairs.

    coinbasetxn.minerdevfund (Evrmore-based nodes): its minimumvalue to the first address; otherwise this chain's
    fallback, if it has one. The dev_fund list (`devfund`, Ravencoin and Evrmore once active): every output of it.
    On Evrmore (and Satori) the list is owed on top of the miner dev fund, in the same output where the script is the
    same. On Ravencoin the node gives a one-output list also as minerdevfund, for Evrmore pool software: that is a
    copy of the same output, checked and not paid twice.
    """
    minerdevfund = (result.get("coinbasetxn") or {}).get("minerdevfund") or {}
    devfund = result.get("devfund")
    outputs = []
    if minerdevfund.get("addresses"):
        outputs.append((int(minerdevfund["minimumvalue"]), address_script(minerdevfund["addresses"][0], devnet)))
    elif CHAINS[CHAIN]["devfund"] and devfund is None:
        fund_address, share = CHAINS[CHAIN]["devfund"]["test" if devnet else "main"]
        outputs.append((int(coinbase_sats * share), address_script(fund_address, devnet)))
    if devfund is not None:
        listed = devfund_outputs(devfund)
        if CHAIN == "rvn":
            if outputs and not any(s == outputs[0][1] and v >= outputs[0][0] for v, s in listed):
                raise ValueError("coinbasetxn.minerdevfund is not one of the devfund outputs")
            outputs = listed
        else:
            for value, script in listed:
                if outputs and outputs[0][1] == script:
                    outputs[0] = (outputs[0][0] + value, script)
                else:
                    outputs.append((value, script))
    if sum(v for v, _ in outputs) > coinbase_sats:
        raise ValueError("dev fund larger than coinbasevalue")
    return outputs

def merkle_from_txids(txids: List[bytes]):
    # https://github.com/maaku/python-bitcoin/blob/master/bitcoin/merkle.py
    if not txids:
        return dsha256(b"")
    if len(txids) == 1:
        return txids[0]
    while len(txids) > 1:
        txids.append(txids[-1])
        txids = list(dsha256(l+r) for l,r in zip(*(iter(txids),)*2))
    return txids[0]

class TemplateState:
    # These refer to the block that we are working on
    height: int = -1

    timestamp: int = -1

    # The address of the miner that first connects is
    # the one that is used
    pub_h160: Optional[str] = None

    # We store the following in hex because they are
    # Used directly in API to the miner
    bits: Optional[str] = None
    target: Optional[str] = None
    headerHash: Optional[str] = None

    version: int = -1
    prevHash: Optional[bytes] = None
    externalTxs: List[str] = []
    seedHash: Optional[bytes] = None
    header: Optional[bytes] = None
    coinbase_tx: Optional[bytes] = None
    coinbase_txid: Optional[bytes] = None

    current_commitment: Optional[str] = None

    new_sessions: Set[RPCSession] = set()
    all_sessions: Set[RPCSession] = set()

    awaiting_update = False

    job_counter = 0
    bits_counter = 0

    def __repr__(self):
        return f"Height:\t\t{self.height}\nAddress:\t\t{self.pub_h160}\nBits:\t\t{self.bits}\nTarget:\t\t{self.target}\nHeader Hash:\t\t{self.headerHash}\nVersion:\t\t{self.version}\nPrevious Header:\t\t{self.prevHash.hex()}\nExtra Txs:\t\t{self.externalTxs}\nSeed Hash:\t\t{self.seedHash.hex()}\nHeader:\t\t{self.header.hex()}\nCoinbase:\t\t{self.coinbase_tx.hex()}\nCoinbase txid:\t\t{self.coinbase_txid.hex()}\nNew sessions:\t\t{self.new_sessions}\nSessions:\t\t{self.all_sessions}"

    def build_block(self, nonce: str, mixHash: str) -> str:
        return(
            self.header.hex()
            + nonce
            + mixHash
            + var_int(len(self.externalTxs) + 1).hex()
            + self.coinbase_tx.hex()
            + "".join(self.externalTxs)
        )


def add_old_state_to_queue(queue, state, drop_after: int):
    id = hex(state.job_counter)[2:]
    if id in queue[1]:
        return
    queue[0].append(id)
    queue[1][id] = state
    while len(queue[0]) > drop_after:
        del queue[1][queue[0].pop(0)]

def lookup_old_state(queue, id: str) -> Optional[TemplateState]:
    return queue[1].get(id, None)


class StratumSession(RPCSession):

    def __init__(
        self,
        state: TemplateState,
        old_states,
        devnet: bool,
        verbose: bool,
        node_url: str,
        node_username: str,
        node_password: str,
        node_port: int,
        transport
    ):
        connection = JSONRPCConnection(JSONRPCv1)
        super().__init__(transport, connection=connection)
        self._state = state
        self._devnet = devnet
        self._verbose = verbose

        self._old_states = old_states

        self._node_url = node_url
        self._node_username = node_username
        self._node_password = node_password
        self._node_port = node_port

        self.name = None

        self.handlers = {
            "mining.subscribe": self.handle_subscribe,
            "mining.authorize": self.handle_authorize,
            "mining.submit": self.handle_submit,
            "eth_submitHashrate": self.handle_eth_submitHashrate
        }

    async def handle_request(self, request):
        if isinstance(request, Request):
            handler = self.handlers.get(request.method, None)
            if not handler:
                return
        else:
            # Do not fail on unknown method
            return
        return await handler_invocation(handler, request)()

    async def connection_lost(self):
        worker = str(self).strip(">").split()[3]
        #print(f'Connection lost: {worker}')
        if self._verbose:
            if self.name:
                print(f"Connection lost: {self.name} ({worker})")
        else:
            hashratedict.pop(worker, None)
            self._state.new_sessions.discard(self)
            self._state.all_sessions.discard(self)
        return await super().connection_lost()

    async def handle_subscribe(self, *args):
        if self not in self._state.all_sessions:
            self._state.new_sessions.add(self)
        self._state.bits_counter += 1
        # We dont support resuming sessions, ensure unique work for unique miners
        return [None, self._state.bits_counter.to_bytes(2, "big").hex()]

    async def handle_authorize(self, username: str, password: str):
        # The first address that connects is the one that is used
        split = username.split(".")
        address = split[0]
        if len(split) > 1:
            self.name = split[1]
        try:
            script = address_script(address, self._devnet)
        except ValueError:
            raise RPCError(20, f"Invalid address {address}")
        if not self._state.pub_h160:
            # The coinbase pays this script (P2PKH or P2SH); pub_h160 keeps its name for the checks below
            self._state.pub_h160 = script
        return True

    async def handle_submit(
        self,
        worker: str,
        job_id: str,
        nonce_hex: str,
        header_hex: str,
        mixhash_hex: str
    ):
        log_file = open("solved_blocks.txt", "a")
        now = datetime.now()
        current_time = now.strftime("%H:%M:%S")
        current_date = now.strftime("%B %d, %Y")

        log_file.write(current_date + " " + current_time + "\n")

        if self._verbose:
            print('Possible solution')
            log_file.write("Possible solution\n")
            print(worker)
            log_file.write(worker + "\n")
            print(job_id)
            log_file.write(job_id + "\n")
            print(header_hex)
            log_file.write(header_hex + "\n")
            print(current_date + " " + current_time)

        # We can still propogate old jobs; there may be a chance that they get used
        state = self._state

        if job_id != hex(state.job_counter)[2:]:
            if self._verbose:
                print("An old job was submitted, trying old states")
            old_state = lookup_old_state(self._old_states, job_id)
            if old_state is not None:
                state = old_state
            else:
                raise RPCError(20, "Miner submitted an old job that we did not have")

        if nonce_hex[:2].lower() == "0x":
            nonce_hex = nonce_hex[2:]
        nonce_hex = bytes.fromhex(nonce_hex)[::-1].hex()
        if mixhash_hex[:2].lower() == "0x":
            mixhash_hex = mixhash_hex[2:]
        mixhash_hex = bytes.fromhex(mixhash_hex)[::-1].hex()

        block_hex = state.build_block(nonce_hex, mixhash_hex)
        print(block_hex)

        data = {
            "jsonrpc": "2.0",
            "id": "0",
            "method": "submitblock",
            "params": [block_hex],
        }
        async with ClientSession() as session:
            async with session.post(
                f"http://{self._node_username}:{self._node_password}@{self._node_url}:{self._node_port}",
                data=json.dumps(data)
            ) as resp:
                json_resp = await resp.json()
                log_file.write(json.dumps(json_resp) + "\n")

                if self._verbose:
                    print(json_resp)

                if json_resp.get("error", None):
                    raise RPCError(20, json_resp["error"])

                result = json_resp.get("result", None)
                if self._verbose:
                    if result == "inconclusive":
                        # inconclusive - valid submission but other block may be better, etc.
                        print("Valid block but inconclusive")
                        log_file.write("Valid block but inconclusive \n")
                    elif result == "duplicate":
                        print("Valid block but duplicate")
                        log_file.write("Valid block but duplicate \n")
                    elif result == "duplicate-inconclusive":
                        print("Valid block but duplicate-inconclusive")
                        log_file.write("Valid block but duplicate-inconclusive \n")
                    elif result == "inconclusive-not-best-prevblk":
                        print("Valid block but inconclusive-not-best-prevblk")
                        log_file.write("Valid block but inconclusive-not-best-prevblk \n")

                if result not in (
                    None,
                    "inconclusive",
                    "duplicate",
                    "duplicate-inconclusive",
                    "inconclusive-not-best-prevblk"
                ):
                    raise RPCError(20, json_resp["result"])

        # Get height from block hex
        block_height = int.from_bytes(
            bytes.fromhex(
                block_hex[(4 + 32 + 32 + 4 + 4) * 2 : (4 + 32 + 32 + 4 + 4 + 4) *2]
            ),
            "little",
            signed=False
        )
        msg = f"Found block (may or may not be accepted by the chain): {block_height}"
        print(msg)
        log_file.write(msg + " \n")
        log_file.write("\n\n\n")
        await self.send_notification("client.show_message", (msg,))
        log_file.close()
        return True

    async def handle_eth_submitHashrate(self, hashrate: str, clientid: str):
    # The clienid is a random hex string
        data = {
            "jsonrpc": "2.0",
            "id": "0",
            "method": "getmininginfo",
            "params": []
        }
        async with ClientSession() as session:
            async with session.post(
                f"http://{self._node_username}:{self._node_password}@{self._node_url}:{self._node_port}",
                data=json.dumps(data)
            ) as resp:
                try:
                    json_obj = await resp.json()
                    if json_obj.get("error", None):
                        raise Exception(json_obj.get("error", None))

                    blocks_int: int = json_obj["result"]["blocks"]
                    difficulty_int: int = json_obj["result"]["difficulty"]
                    networkhashps_int: int = json_obj["result"]["networkhashps"]

                except Exception as e:
                    print("Failed to query mininginfo from node")
                    import traceback
                    traceback.print_exc()
                    exit(1)

        hashrate = int(hashrate, 16)
        worker = str(self).strip(">").split()[3]
        hashratedict.update({worker: hashrate})
        totalHashrate = 0

        print(f"----------------------------")
        #print(self._state.worker)
        for x, y in hashratedict.items():
            totalHashrate += y
            print(f"Reported Hashrate: {round(y / 1000000, 2)}Mh/s for ID: {x}")
        print(f"----------------------------")
        print(f"Total Reported Hashrate: {round(totalHashrate / 1000000, 2)}Mh/s")

        if devnet == True:
            print(f"Network Hashrate: {round(networkhashps_int / 1000000, 2)}Mh/s")
        else:
            print(f"Network Hashrate: {round(networkhashps_int / 1000000000000, 2)}Th/s")

        if totalHashrate != 0:
            TTF = difficulty_int * 2**32 / totalHashrate
            if devnet == True:
                msg = f"Estimated time to find: {round(TTF)} seconds"
            else:
                msg = f"Estimated time to find: {round(TTF / 86400, 2)} days"
            print(msg)
            await self.send_notification("client.show_message", (msg,))
        else:
            print("Mining software has yet to send data")
        return True

async def stateUpdater(
    state: TemplateState,
    old_states,
    drop_after,
    devnet,
    verbose,
    node_url: str,
    node_username: str,
    node_password: str,
    node_port: int
):
    if not state.pub_h160:
        return
    data = {
        "jsonrpc": "2.0",
        "id": "0",
        "method": "getblocktemplate",
        "params":[]
    }
    async with ClientSession() as session:
        async with session.post(
            f"http://{node_username}:{node_password}@{node_url}:{node_port}",
            data=json.dumps(data)
        ) as resp:
            try:
                json_obj = await resp.json()
                if json_obj.get("error", None):
                    raise Exception(json_obj.get("error", None))

                version_int: int = json_obj["result"]["version"]
                height_int: int = json_obj["result"]["height"]
                bits_hex: str = json_obj["result"]["bits"]
                prev_hash_hex: str = json_obj["result"]["previousblockhash"]
                txs_list: List = json_obj["result"]["transactions"]
                coinbase_sats_int: int = json_obj["result"]["coinbasevalue"]
                # Absent when the node has segwit off; then the coinbase has no witness and no commitment
                witness_hex: str = json_obj["result"].get("default_witness_commitment", "")
                # Ravencoin/Evrmore round 12: optional coinbase outputs the node asks pool software to add.
                # fee_split vetoes (FG-6) the node operator set with -fundveto / setfundveto, and mineable asset
                # claims (assets_v2) the node selected; both are value-0 outputs, and leaving them out is valid.
                feesplit = json_obj["result"].get("feesplit") or {}
                veto_scripts: List[str] = feesplit.get("veto_scripts", [])
                mineable = json_obj["result"].get("mineable") or {}
                mineable_claims: List = [c for c in mineable.get("claims", []) if c.get("selected")]
                # The dev funds the node requires, read before the state changes: a template whose fund can't be paid
                # is refused
                devfund_outputs_list = required_outputs(json_obj["result"], devnet, coinbase_sats_int)
                template_extras = json.dumps([veto_scripts, mineable_claims, [(v, s.hex()) for v, s in devfund_outputs_list]], sort_keys=True)
                coinbase_flags_hex: str = json_obj["result"]["coinbaseaux"]["flags"]
                target_hex: str = json_obj["result"]["target"]

                # never below the node's mintime (median time past + 1), or the block is time-too-old
                ts = max(int(time.time()), int(json_obj["result"].get("mintime", 0)))
                new_witness = (witness_hex + template_extras) != state.current_commitment
                state.current_commitment = witness_hex + template_extras
                state.target = target_hex
                state.bits = bits_hex
                state.version = version_int
                state.prevHash = bytes.fromhex(prev_hash_hex)[::-1]

                new_block = False

                original_state = None

                # The following will only change when there is a new block.
                # Force update is unnecessary
                if state.height == -1 or state.height != height_int:
                    original_state = deepcopy(state)
                    # New block, update everything
                    if verbose:
                        print('New block, update state')
                    new_block = True

                    # Seed hash of the epoch of this height. Derived from the height each time (a few hundred keccak
                    # rounds at most): the old update looked at the previous height, so the first job of every epoch
                    # carried the last epoch's seed and miners hashed it with the wrong DAG.
                    seed_hash = bytes(32)
                    for _ in range(height_int // KAWPOW_EPOCH_LENGTH):
                        k = sha3.keccak_256()
                        k.update(seed_hash)
                        seed_hash = k.digest()
                    state.seedHash = seed_hash
                    # Done with seed hash #
                    state.height = height_int

                # The following occurs during both new blocks & new txs & nothing happens for 60s (magic number)
                if new_block or new_witness or state.timestamp + 60 < ts:
                    # Generate coinbase #

                    if original_state is None:
                        original_state = deepcopy(state)

                    bytes_needed_sub_1 = 0
                    while True:
                        if state.height <= (2 ** (7 + (8 * bytes_needed_sub_1))) - 1:
                            break
                        bytes_needed_sub_1 += 1

                    bip34_height = state.height.to_bytes(bytes_needed_sub_1 + 1, "little")

                    # Note that there is a max allowed length of arbitrary data.
                    # I forget what it is (TODO lol) but note that this string is close
                    # to the max.
                    arbitrary_data = b"with a little help from satori-kawpow-stratum-proxy"
                    coinbase_script = (
                        op_push(len(bip34_height))
                        + bip34_height
                        + op_push(len(arbitrary_data))
                        + arbitrary_data
                    )
                    coinbase_txin = (
                        bytes(32)
                        + b"\xff"*4
                        + var_int(len(coinbase_script))
                        + coinbase_script
                        + b"\xff"*4
                    )
                    vout_to_miner = state.pub_h160

                    # Dev fund: the miner dev fund and the dev_fund list the node gives (required_outputs), otherwise
                    # this chain's fallback, if it has one. The miner gets the rest of coinbasevalue, so the coinbase
                    # never pays more than the node allows (bad-cb-amount).
                    devfund_outputs = devfund_outputs_list
                    miner_sats = coinbase_sats_int - sum(v for v, _ in devfund_outputs)
                    assert miner_sats >= 0, "dev fund larger than coinbasevalue"

                    # Concerning the default_witness_commitment:
                    # https://github.com/bitcoin/bips/blob/master/bip-0141.mediawiki#commitment-structure
                    # Because the coinbase tx is '00'*32 in witness commit,
                    # We can take what the node gives us directly without changing it
                    # (This assumes that the txs are in the correct order, but I think
                    # that is a safe assumption)

                    outputs = [tx_out(miner_sats, vout_to_miner)]
                    outputs += [tx_out(v, script) for v, script in devfund_outputs]
                    # Mineable claims: the miner's output is its own script plus the claim's asset suffix (the
                    # miner script must be one of mineable.bases: P2PKH and P2SH are), the fund output is complete
                    if vout_to_miner[:3] == b"\x76\xa9\x14" or vout_to_miner[:2] == b"\xa9\x14":
                        for claim in mineable_claims[: int(mineable.get("claim_limit", 0))]:
                            outputs.append(tx_out(0, vout_to_miner + bytes.fromhex(claim["miner_script_suffix"])))
                            if claim.get("fund_script"):
                                outputs.append(tx_out(0, bytes.fromhex(claim["fund_script"])))
                    outputs += [tx_out(0, bytes.fromhex(v)) for v in veto_scripts]
                    if witness_hex:
                        outputs.append(tx_out(0, bytes.fromhex(witness_hex)))
                    vouts = var_int(len(outputs)) + b"".join(outputs)

                    if witness_hex:
                        state.coinbase_tx = (
                            int(1).to_bytes(4, "little")
                            + b"\x00\x01"
                            + b"\x01"
                            + coinbase_txin
                            + vouts
                            + b"\x01\x20"
                            + bytes(32)
                            + bytes(4)
                        )
                    else:
                        state.coinbase_tx = int(1).to_bytes(4, "little") + b"\x01" + coinbase_txin + vouts + bytes(4)

                    coinbase_no_wit = (
                        int(1).to_bytes(4, "little")
                        + b"\x01"
                        + coinbase_txin
                        + vouts
                        + bytes(4)
                    )
                    state.coinbase_txid = dsha256(coinbase_no_wit)


                    # Create merkle & update txs
                    txids = [state.coinbase_txid]
                    incoming_txs = []
                    for tx_data in txs_list:
                        incoming_txs.append(tx_data["data"])
                        txids.append(bytes.fromhex(tx_data["txid"])[::-1])
                    state.externalTxs = incoming_txs
                    merkle = merkle_from_txids(txids)

                    # Done create merkle & update txs

                    state.header = (
                        version_int.to_bytes(4, "little")
                        + state.prevHash
                        + merkle
                        + ts.to_bytes(4, "little")
                        + bytes.fromhex(bits_hex)[::-1]
                        + state.height.to_bytes(4, "little")
                    )

                    state.headerHash = dsha256(state.header)[::-1].hex()
                    state.timestamp = ts

                    state.job_counter += 1
                    add_old_state_to_queue(old_states, original_state, drop_after)

                    for session in state.all_sessions:
                        await session.send_notification(
                            "mining.set_target", (target_hex,)
                        )
                        await session.send_notification(
                            "mining.notify",
                            (
                                hex(state.job_counter)[2:],
                                state.headerHash,
                                state.seedHash.hex(),
                                target_hex,
                                True,
                                state.height,
                                bits_hex
                            )
                        )

                for session in state.new_sessions:
                    state.all_sessions.add(session)
                    await session.send_notification("mining.set_target", (target_hex,))
                    await session.send_notification(
                        "mining.notify",
                        (
                            hex(state.job_counter)[2:],
                            state.headerHash,
                            state.seedHash.hex(),
                            target_hex,
                            True,
                            state.height,
                            bits_hex
                        )
                    )

                state.new_sessions.clear()

            except Exception as e:
                print("Failed to query blocktemplate from node")
                import traceback
                traceback.print_exc()
                print("Sleeping for 5 minutes.\nAny solutions found during this time may not be current.\nTry restarting the proxy.")
                await asyncio.sleep(300)

if __name__ == "__main__":

    def check_bool(x) -> bool:
        if isinstance(x, str):
            return x.lower()[0] == "t"
        return bool(x)

    if len(sys.argv) < 7:
        print("arguments must be: proxy_port, node_ip, node_username, node_password, node_port, listen_externally, (optional: devnet, verbose, chain sat|evr|rvn)")
        exit(0)

    proxy_port = int(sys.argv[1])
    node_url = str(sys.argv[2])
    node_username = urllib.parse.quote(str(sys.argv[3]), safe="")
    node_password = urllib.parse.quote(str(sys.argv[4]), safe="")
    node_port = int(sys.argv[5])
    should_listen_externaly = check_bool(sys.argv[6])
    devnet = False
    verbose = False
    if len(sys.argv) > 7:
        devnet = check_bool(sys.argv[7])
    if len(sys.argv) > 8:
        verbose = check_bool(sys.argv[8])
    if len(sys.argv) > 9:
        CHAIN = sys.argv[9].lower()
        if CHAIN not in CHAINS:
            print(f"chain must be one of {', '.join(CHAINS)}")
            exit(0)
        KAWPOW_EPOCH_LENGTH = CHAINS[CHAIN]["epoch"]

    if not os.path.exists("./submit_history"):
        os.mkdir("./submit_history")

    print("Starting stratum converter")

    # The shared state
    state = TemplateState()
    # Stores old state info
    historical_states = [list(), dict()]
    # only save 20 historic states (magic number)
    store = 20

    session_generator = partial(
        StratumSession,
        state,
        historical_states,
        devnet,
        verbose,
        node_url,
        node_username,
        node_password,
        node_port,
    )

    async def updateState():
        while True:
            await stateUpdater(
                state,
                historical_states,
                store,
                devnet,
                verbose,
                node_url,
                node_username,
                node_password,
                node_port,
            )
            # Check for new blocks / new transactions every 0.1 seconds
            # stateUpdater should fast fail if no differences
            await asyncio.sleep(0.1)

    async def beginServing():
        server = await serve_rs(
            session_generator,
            None if should_listen_externaly else "127.0.0.1",
            proxy_port,
            reuse_address=True,
        )
        await server.serve_forever()

    async def execute():
        async with TaskGroup(wait=any) as group:
            await group.spawn(updateState())
            await group.spawn(beginServing())

        for task in group.tasks:
            if not task.cancelled():
                exc = task.exception()
                if exc:
                    raise exc

    asyncio.run(execute())
