"""The router's forward pass on a remote GPU host (selection/remote_router.py)."""

from __future__ import annotations

import base64
import os
import tempfile
import unittest

import pytest

from fugal_gateway.selection import remote_router as R

np = pytest.importorskip("numpy")  # beside the router only (fugal-core brings it)

try:
    import torch  # noqa: F401

    HAVE_TORCH = True
except ImportError:  # the remote path returns a torch tensor, as the local router does
    HAVE_TORCH = False

EXPECT = {"profile": "p" * 64, "backbone_revision": "r" * 40, "input_cap_tokens": 2048}


def unit(dim=8, seed=0):
    v = np.random.default_rng(seed).standard_normal(dim).astype(np.float32)
    return (v / np.linalg.norm(v)).astype(np.float32)


def answer(vec, **over):
    j = {"object": "fugal.embedding", **EXPECT, "device": "cuda", "selfcheck": True,
         "embedding_f32_b64": base64.b64encode(vec.astype("<f4").tobytes()).decode()}
    j.update(over)
    return j


class LocalRouter:
    success_profile = True

    def __init__(self):
        self.calls = 0

    def hidden(self, messages):
        self.calls += 1
        return "LOCAL"

    def compute(self):
        return {"dtype": "bfloat16"}


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def cfg(**over):
    base = {"url": "https://10.142.0.4:8444", "ca_file": "/ca.pem", "token": "t",
            "timeout_s": 2.0, "cooldown_s": 30.0}
    base.update(over)
    return R.RemoteConfig(**base)


MSGS = [{"role": "system", "content": "s"}, {"role": "user", "content": "the question"}]


@unittest.skipUnless(HAVE_TORCH, "torch not installed")
class Hidden(unittest.TestCase):
    def make(self, post, clock=None):
        local = LocalRouter()
        emb = R.RemoteEmbedder(local, cfg(), expect=EXPECT, dim=8, post=post,
                               clock=clock or Clock())
        return emb, local

    def test_remote_vector_is_used_exactly_and_only_the_question_is_sent(self):
        v, sent = unit(), []
        emb, local = self.make(lambda body: sent.append(body) or answer(v))
        out = emb.hidden(MSGS)
        self.assertTrue(np.array_equal(out.numpy(), v))
        self.assertEqual(sent, [{"text": "the question"}])
        self.assertEqual((local.calls, emb.status["remote_ok"], emb.status["fallbacks"]), (0, 1, 0))
        self.assertEqual(emb.compute(), {"dtype": "bfloat16"})  # the rest is the local router's

    def test_failures_fall_back_and_cool_down(self):
        clock, calls = Clock(), []

        def post(body):
            calls.append(1)
            raise TimeoutError("slow")

        emb, local = self.make(post, clock)
        self.assertEqual(emb.hidden(MSGS), "LOCAL")
        self.assertEqual(emb.hidden(MSGS), "LOCAL")  # cooling down: remote not asked
        self.assertEqual((len(calls), local.calls), (1, 2))
        self.assertEqual(emb.status["last_fallback_reason"], "TimeoutError")
        clock.t += 31
        emb.hidden(MSGS)
        self.assertEqual(len(calls), 2)

    def test_refused_answers_fall_back(self):
        v = unit()
        bad = {
            "another profile": answer(v, profile="q" * 64),
            "another cap": answer(v, input_cap_tokens=4096),
            "self-check not passed": answer(v, selfcheck=False),
            "wrong size": answer(unit(dim=4)),
            "not unit length": answer(v * 2),
            "not finite": answer(np.full(8, np.nan, dtype=np.float32)),
            "not an embedding": {"object": "fugal.route"},
        }
        for name, j in bad.items():
            with self.subTest(name):
                emb, local = self.make(lambda body, j=j: j)
                self.assertEqual(emb.hidden(MSGS), "LOCAL")
                self.assertEqual(emb.status["fallbacks"], 1)

    def test_a_legacy_head_never_goes_remote(self):
        local = LocalRouter()
        local.success_profile = False
        emb = R.RemoteEmbedder(local, cfg(), expect=EXPECT, dim=8,
                               post=lambda b: self.fail("asked"))
        self.assertEqual(emb.hidden(MSGS), "LOCAL")


class Config(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        self.token = os.path.join(d, "token")
        with open(self.token, "w") as f:
            f.write("abc123\n")
        self.ca = os.path.join(os.path.dirname(__file__), "..", "..", "deploy", "router-remote",
                               "router-ca.pem")

    def env(self, **over):
        e = {R.URL_ENV: "https://10.142.0.4:8444", R.CA_ENV: self.ca, R.TOKEN_ENV: self.token}
        e.update(over)
        return e

    def test_off_by_default(self):
        self.assertIsNone(R.read_config({}))
        with self.assertRaisesRegex(R.RemoteConfigError, "is not"):
            R.read_config({R.CA_ENV: self.ca})

    def test_the_token_is_optional(self):
        c = R.read_config(self.env(**{R.TOKEN_ENV: ""}))
        self.assertIsNone(c.token)

    def test_reads_a_good_config(self):
        c = R.read_config(self.env(**{R.TIMEOUT_ENV: "1.5"}))
        self.assertEqual((c.url, c.token, c.timeout_s, c.cooldown_s),
                         ("https://10.142.0.4:8444", "abc123", 1.5, 30.0))

    def test_refusals(self):
        for over, pat in (
            ({R.URL_ENV: "http://10.142.0.4:8090"}, "https"),
            ({R.URL_ENV: "https://10.142.0.4:8444/v1"}, "https"),
            ({R.CA_ENV: ""}, "needs"),
            ({R.CA_ENV: "/nonexistent.pem"}, "PEM"),
            ({R.TOKEN_ENV: "/nonexistent-token"}, "cannot read"),
            ({R.TIMEOUT_ENV: "0"}, "must be in"),
            ({R.TIMEOUT_ENV: "abc"}, "number"),
        ):
            with self.subTest(over), self.assertRaisesRegex(R.RemoteConfigError, pat):
                R.read_config(self.env(**over))


if __name__ == "__main__":
    unittest.main()
