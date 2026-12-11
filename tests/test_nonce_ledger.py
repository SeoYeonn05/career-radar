from pathlib import Path
import pytest
from career_radar.bridge.nonce_ledger import *
def item(n="n-1"): return NonceEntry(n.ljust(32,"x"),"15-1","a"*64,"exec-1")
def test_unique_append_and_duplicate_block(tmp_path):
 nonce1="n-1"+"x"*29
 nonce2="n-2"+"x"*29
 l=NonceLedger(tmp_path/"secure"/"nonces.jsonl"); l.consume(item(nonce1)); l.consume(item(nonce2))
 assert [x.nonce for x in l.entries()]==[nonce1,nonce2]
 with pytest.raises(NonceReuseError): l.consume(item(nonce1))
 assert (tmp_path/"secure"/"nonces.jsonl").stat().st_mode & 0o777 == 0o600
def test_partial_or_malformed_ledger_fails_closed(tmp_path):
 p=tmp_path/"secure"/"nonces.jsonl"; p.parent.mkdir(mode=0o700); p.write_bytes(b"{partial"); p.chmod(0o600)
 with pytest.raises(NonceLedgerError,match="incomplete"): NonceLedger(p).entries()
 p.write_text('{"bad":1}\n',encoding="utf8"); p.chmod(0o600)
 with pytest.raises(NonceLedgerError,match="malformed"): NonceLedger(p).consume(item())
def test_insecure_directory_or_empty_fields_are_rejected(tmp_path):
 d=tmp_path/"open"; d.mkdir(mode=0o755); d.chmod(0o755)
 with pytest.raises(NonceLedgerError,match="private"): NonceLedger(d/"n.jsonl").consume(item())
 with pytest.raises(ValueError): NonceLedger(tmp_path/"secure"/"n").consume(NonceEntry("","15","a"*64,"exec"))


def test_bad_approval_digest_and_short_nonce_are_rejected():
    with pytest.raises(ValueError, match="SHA-256"):
        NonceEntry("n" * 32, "15-1", "bad", "exec-1")
    with pytest.raises(ValueError, match="24 characters"):
        NonceEntry("short", "15-1", "a" * 64, "exec-1")
