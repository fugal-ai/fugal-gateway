import pytest
import sr25519

from fugal_gateway.chain import keys
from fugal_gateway.chain.reader import ChainReader
from tests.fakes.chain import RAO, ChainDown, FakeChain

ALICE = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"  # the well-known dev address
ALICE_PUB = "d43593c715fdd31c61141abd04a99fd6822c8558854ccde39a5684e7a56da27d"


def pair(seed: int = 7):
    pub, sec = sr25519.pair_from_seed(bytes([seed]) * 32)
    return keys.ss58_encode(pub), (pub, sec)


def test_ss58_known_vector():
    assert keys.ss58_decode(ALICE).hex() == ALICE_PUB
    assert keys.ss58_encode(bytes.fromhex(ALICE_PUB)) == ALICE


@pytest.mark.parametrize("bad", ["", "notbase58!", ALICE[:-1], ALICE[:-1] + "Z", "1" * 48, 5])
def test_ss58_rejects(bad):
    with pytest.raises(keys.KeyError_):
        keys.ss58_decode(bad)  # type: ignore[arg-type]


def test_ss58_rejects_other_network_prefix():
    polkadot = keys.ss58_encode(bytes.fromhex(ALICE_PUB), prefix=0)
    with pytest.raises(keys.KeyError_):
        keys.ss58_decode(polkadot)


def test_verify_raw_and_wallet_wrapped():
    addr, kp = pair()
    msg = b'{"a":1}'
    assert keys.verify_sr25519(addr, msg, sr25519.sign(kp, msg))
    assert keys.verify_sr25519(addr, msg, sr25519.sign(kp, msg).hex())
    assert keys.verify_sr25519(addr, msg, "0x" + sr25519.sign(kp, msg).hex())
    wrapped = sr25519.sign(kp, b"<Bytes>" + msg + b"</Bytes>")
    assert keys.verify_sr25519(addr, msg, wrapped)


def test_verify_refuses_wrong_key_message_or_signature():
    addr, kp = pair(1)
    other, _ = pair(2)
    sig = sr25519.sign(kp, b"m")
    assert not keys.verify_sr25519(other, b"m", sig)
    assert not keys.verify_sr25519(addr, b"n", sig)
    assert not keys.verify_sr25519(addr, b"m", bytes(64))
    with pytest.raises(keys.KeyError_):
        keys.verify_sr25519(addr, b"m", "zz")
    with pytest.raises(keys.KeyError_):
        keys.verify_sr25519(addr, b"m", b"short")


def test_fake_chain_is_a_chain_reader_and_pins_reads():
    chain: ChainReader = FakeChain(head=100)
    assert isinstance(chain, FakeChain)
    chain.set_stake(70, ALICE, 5 * RAO, block=90)
    chain.set_stake(70, ALICE, 9 * RAO, block=110)
    assert chain.stake_alpha_rao(70, ALICE, 100) == 5 * RAO
    assert chain.stake_alpha_rao(70, ALICE, 89) == 0
    chain.advance(20)
    head = chain.finalized_head()
    assert head.block == 120 and head.block_hash == chain.block_hash(120)
    assert chain.stake_alpha_rao(70, ALICE, head.block) == 9 * RAO
    assert chain.uid_of(70, ALICE, head.block) is None
    chain.fail("uid_of")
    with pytest.raises(ChainDown):
        chain.uid_of(70, ALICE, head.block)
