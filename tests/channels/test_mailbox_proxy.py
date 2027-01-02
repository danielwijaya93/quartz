from __future__ import annotations

import asyncio
import contextlib
import hashlib
import subprocess
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from quartz.channels.jmap import JmapAdapter, JmapConfig
from quartz.channels.mailbox_proxy import ProxyMailboxAdapter
from quartz.channels.types import InboundAttachment, InboundMessage, OutboundAttachment, OutboundMessage

_REPO_ROOT = Path(__file__).resolve().parents[2]

_GO_SERVER_HARNESS = r"""
package main

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"flag"
	"fmt"
	"io"
	"os"
	"os/signal"
	"path/filepath"
	"sync"
	"syscall"

	"github.com/danielwijaya93/quartz/internal/jmap"
	"github.com/danielwijaya93/quartz/internal/mailboxproxy"
)

type testAdapter struct {
	mu       sync.Mutex
	saved    string
	hash     string
	size     int64
	skipNext bool
}

func (a *testAdapter) Name() string                                      { return "email" }
func (a *testAdapter) SelfAddress() string                               { return "agent@q.network" }
func (a *testAdapter) SetKnownCheck(func(string) bool)                   {}
func (a *testAdapter) SetUnknownFilter(func([]string) []string)          {}
func (a *testAdapter) DiscoverSession(context.Context) (*jmap.Session, error) {
	return &jmap.Session{AccountID: "acc-1", Capabilities: []string{}}, nil
}
func (a *testAdapter) CatchUp(context.Context, jmap.MessageHandler) (int, error) { return 0, nil }
func (a *testAdapter) Start(ctx context.Context, _ jmap.MessageHandler) error {
	<-ctx.Done()
	return ctx.Err()
}
func (a *testAdapter) SendReply(context.Context, jmap.OutboundReply) (*string, error) {
	id := "r-1"
	return &id, nil
}
func (a *testAdapter) SendNewThread(_ context.Context, msg jmap.OutboundMessage) (jmap.OutboundSent, error) {
	if len(msg.Attachments) > 0 {
		src, err := os.Open(msg.Attachments[0].Path)
		if err != nil {
			return jmap.OutboundSent{}, err
		}
		defer src.Close()
		dst, err := os.OpenFile(a.saved, os.O_CREATE|os.O_TRUNC|os.O_WRONLY, 0o600)
		if err != nil {
			return jmap.OutboundSent{}, err
		}
		defer dst.Close()
		h := sha256.New()
		n, err := io.Copy(io.MultiWriter(dst, h), src)
		if err != nil {
			return jmap.OutboundSent{}, err
		}
		a.mu.Lock()
		a.hash = hex.EncodeToString(h.Sum(nil))
		a.size = n
		a.mu.Unlock()
	}
	mid := "m-1"
	return jmap.OutboundSent{ThreadID: "t-1", MessageID: &mid}, nil
}
func (a *testAdapter) SetKeywords(context.Context, string, map[string]*bool) error { return nil }
func (a *testAdapter) MarkProcessed(context.Context, jmap.InboundMessage) error    { return nil }
func (a *testAdapter) DownloadAttachment(_ context.Context, _ jmap.InboundMessage, att jmap.InboundAttachment, _ string) (string, error) {
	if att.AttachmentID == "missing" {
		return "", nil
	}
	return a.saved, nil
}
func (a *testAdapter) Close() error { return nil }

func main() {
	sock := flag.String("sock", "", "socket path")
	store := flag.String("store", "", "stored attachment path")
	flag.Parse()
	if err := os.MkdirAll(filepath.Dir(*store), 0o755); err != nil {
		panic(err)
	}
	srv := mailboxproxy.NewServer(&testAdapter{saved: *store}, *sock, []int{os.Getuid()})
	if err := srv.Start(); err != nil {
		panic(err)
	}
	fmt.Println("READY")
	sig := make(chan os.Signal, 1)
	signal.Notify(sig, syscall.SIGTERM, syscall.SIGINT)
	<-sig
	_ = srv.Close()
}
"""


def _write_deterministic_file(path: Path, size: int) -> str:
    h = hashlib.sha256()
    chunk = bytearray(1024 * 1024)
    for i in range(len(chunk)):
        chunk[i] = (i * 31 + 17) & 0xFF
    rem = size
    block = 0
    with path.open("wb") as fh:
        while rem > 0:
            n = min(rem, len(chunk))
            chunk[0] = block & 0xFF
            block += 1
            view = memoryview(chunk)[:n]
            fh.write(view)
            h.update(view)
            rem -= n
    return h.hexdigest()


def _sha256_file(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    total = 0
    with path.open("rb") as fh:
        while True:
            buf = fh.read(1024 * 1024)
            if not buf:
                break
            h.update(buf)
            total += len(buf)
    return h.hexdigest(), total


def _start_go_harness(tmp_path: Path) -> tuple[subprocess.Popen[str], Path, Path]:
    harness_dir = _REPO_ROOT / ".pytest_mailboxproxy_harness"
    harness_dir.mkdir(exist_ok=True)
    harness_src = harness_dir / "main.go"
    harness_bin = tmp_path / "proxy_harness"
    sock = tmp_path / "proxy.sock"
    store = tmp_path / "stored.bin"
    try:
        harness_src.write_text(_GO_SERVER_HARNESS, encoding="utf-8")
        subprocess.run(
            ["go", "build", "-o", str(harness_bin), f"./{harness_dir.name}"],
            cwd=_REPO_ROOT,
            check=True,
        )
    finally:
        harness_src.unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            harness_dir.rmdir()
    proc = subprocess.Popen(
        [str(harness_bin), "-sock", str(sock), "-store", str(store)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    return proc, sock, store


@pytest.mark.asyncio
async def test_go_server_python_client_50mib_round_trip_and_o_excl(tmp_path: Path) -> None:
    proc, sock, store = _start_go_harness(tmp_path)
    adapter = ProxyMailboxAdapter(sock, name="email", self_address="agent@q.network")
    try:
        assert proc.stdout is not None
        ready = proc.stdout.readline().strip()
        assert ready == "READY"

        # 50 MiB upload + download round-trip across Go server <-> Python client.
        total_size = 50 * 1024 * 1024
        src = tmp_path / "big.bin"
        want_hash = _write_deterministic_file(src, total_size)

        sent = await adapter.send_new_thread(
            OutboundMessage(
                recipient="human@q.network",
                subject="50 MiB interop",
                text="streaming",
                attachments=(
                    OutboundAttachment(path=src, filename="big.bin", content_type="application/octet-stream"),
                ),
            )
        )
        assert sent.thread_id == "t-1"
        stored_hash, stored_size = _sha256_file(store)
        assert stored_size == total_size
        assert stored_hash == want_hash

        msg = InboundMessage(
            channel="email",
            thread_id="t-1",
            message_id="m-1",
            sender="human@q.network",
            sender_name=None,
            subject="50 MiB interop",
            text="",
            raw_text="",
            timestamp="2026-12-28T00:00:00Z",
        )
        dl_dir = tmp_path / "dl"
        att = InboundAttachment(attachment_id="att-big", filename="big.bin", content_type="application/octet-stream")
        saved = await adapter.download_attachment(msg, att, dl_dir)
        assert saved is not None
        got_hash, got_size = _sha256_file(saved)
        assert got_size == total_size
        assert got_hash == want_hash

        # O_EXCL no-overwrite guarantee: pre-existing file must not be overwritten.
        existing = dl_dir / "keep.bin"
        existing.write_bytes(b"existing-bytes")
        att_keep = InboundAttachment(
            attachment_id="att-keep", filename="keep.bin", content_type="application/octet-stream"
        )
        store.write_bytes(b"new-bytes")
        results = await asyncio.gather(*(adapter.download_attachment(msg, att_keep, dl_dir) for _ in range(4)))
        assert existing.read_bytes() == b"existing-bytes"
        paths = [p for p in results if p is not None]
        assert len(paths) == 4
        assert existing not in paths
        assert len(set(paths)) == 4
        for p in paths:
            assert p.read_bytes() == b"new-bytes"

        # 0-byte upload + download round-trip.
        empty_src = tmp_path / "empty.bin"
        empty_src.write_bytes(b"")
        await adapter.send_new_thread(
            OutboundMessage(
                recipient="human@q.network",
                subject="empty",
                text="",
                attachments=(
                    OutboundAttachment(path=empty_src, filename="empty.bin", content_type="application/octet-stream"),
                ),
            )
        )
        assert store.stat().st_size == 0
        dl_empty = await adapter.download_attachment(
            msg,
            InboundAttachment(attachment_id="att-empty", filename="empty.bin", content_type="application/octet-stream"),
            tmp_path / "dl_empty",
        )
        assert dl_empty is not None and dl_empty.stat().st_size == 0

        # Server returning None ({path: nil}) must not create dest_dir or any file.
        dl_none_dir = tmp_path / "dl_none"
        dl_none = await adapter.download_attachment(
            msg,
            InboundAttachment(attachment_id="missing", filename="missing.bin", content_type="application/octet-stream"),
            dl_none_dir,
        )
        assert dl_none is None
        assert not dl_none_dir.exists()
    finally:
        await adapter.close()
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


class _ChunkResp:
    def __init__(self, total_bytes: int, chunk_size: int = 8192) -> None:
        self.headers = {"content-length": str(total_bytes)}
        self._chunk = b"x" * chunk_size
        self._remaining = total_bytes

    async def aiter_bytes(self):
        rem = self._remaining
        chunk = self._chunk
        clen = len(chunk)
        while rem > 0:
            if rem >= clen:
                rem -= clen
                yield chunk
            else:
                yield chunk[:rem]
                rem = 0


@pytest.mark.asyncio
async def test_stream_bounded_to_tempfile_batches_writes_and_enforces_limit() -> None:
    total = 50 * 1024 * 1024
    cfg = JmapConfig(
        server_url="https://example.invalid/jmap/",
        username="u",
        password="p",
        self_address="u@example.invalid",
        max_inbound_attachment_bytes=60 * 1024 * 1024,
    )
    adapter = JmapAdapter(cfg)
    real_to_thread = asyncio.to_thread
    calls = 0

    async def counting_to_thread(func, /, *args, **kwargs):
        nonlocal calls
        calls += 1
        return await real_to_thread(func, *args, **kwargs)

    try:
        with tempfile.TemporaryDirectory() as td:
            t0 = time.perf_counter()
            with patch("quartz.channels.jmap.asyncio.to_thread", side_effect=counting_to_thread):
                p = await adapter._stream_bounded_to_tempfile(_ChunkResp(total), Path(td), "bench.bin")
            elapsed = time.perf_counter() - t0
            assert p is not None
            assert p.stat().st_size == total
            # 50 MiB in 8 KiB chunks batched at 1 MiB should flush exactly 50 times.
            assert calls == 50, f"expected 50 to_thread calls, got {calls} ({elapsed:.3f}s)"

        # Stream exceeding limit must be rejected and leave no temp file behind.
        small_cfg = JmapConfig(
            server_url="https://example.invalid/jmap/",
            username="u",
            password="p",
            self_address="u@example.invalid",
            max_inbound_attachment_bytes=1024 * 1024,
        )
        small_adapter = JmapAdapter(small_cfg)
        try:
            with tempfile.TemporaryDirectory() as td:
                resp = _ChunkResp(2 * 1024 * 1024)
                resp.headers = {}  # bypass content-length precheck to exercise streaming limit
                p = await small_adapter._stream_bounded_to_tempfile(resp, Path(td), "too_big.bin")
                assert p is None
                assert list(Path(td).iterdir()) == []
        finally:
            await small_adapter.close()
    finally:
        await adapter.close()
