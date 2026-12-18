"""Tests for multimodal image input, provider conversion, and compaction."""

from __future__ import annotations

import base64
from pathlib import Path
from types import SimpleNamespace

import pytest

from quartz.core.compact import _serialize_for_summary
from quartz.core.images import (
    ImageAttachment,
    build_user_content,
    content_to_text,
    extract_inline_image_mentions,
    load_image_file,
    parse_data_url,
)

_TINY_PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"


def test_load_image_file_and_build_content(tmp_path: Path) -> None:
    img_path = tmp_path / "sample.png"
    img_path.write_bytes(_TINY_PNG)

    att = load_image_file(img_path)
    assert att.mime_type == "image/png"
    assert att.label == "sample.png"
    assert base64.b64decode(att.data_b64) == _TINY_PNG

    assert build_user_content("hello", []) == "hello"
    content = build_user_content("describe this", [att])
    assert isinstance(content, list)
    assert content[0] == {"type": "text", "text": "describe this"}
    assert content[1]["type"] == "image_url"
    parsed = parse_data_url(content[1]["image_url"]["url"])
    assert parsed == ("image/png", att.data_b64)
    assert content_to_text(content) == "describe this\n[image]"


def test_prune_old_images_keeps_recent_and_preserves_original() -> None:
    from quartz.core.images import prune_old_images

    def img_msg(label: str) -> dict:
        return {
            "role": "user",
            "content": [
                {"type": "text", "text": label},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{label}"}},
            ],
        }

    msgs = [img_msg("img1"), {"role": "assistant", "content": "ok"}, img_msg("img2"), img_msg("img3")]
    pruned = prune_old_images(msgs, keep_recent=2)

    # Original list is not mutated
    assert msgs[0]["content"][1]["type"] == "image_url"
    # Oldest image is replaced with placeholder, newest 2 kept
    assert pruned[0]["content"][1] == {"type": "text", "text": "[omitted older image]"}
    assert pruned[2]["content"][1]["type"] == "image_url"
    assert pruned[3]["content"][1]["type"] == "image_url"


def test_load_image_file_errors(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_image_file(tmp_path / "missing.png")

    txt = tmp_path / "notes.txt"
    txt.write_text("hi")
    with pytest.raises(ValueError, match="Unsupported image format"):
        load_image_file(txt)


def test_extract_inline_image_mentions(tmp_path: Path) -> None:
    img = tmp_path / "shot.png"
    img.write_bytes(_TINY_PNG)
    code = tmp_path / "app.py"
    code.write_text("print(1)\n")

    found = extract_inline_image_mentions("Check @shot.png, @app.py, @missing.png, and @shot.png.", tmp_path)
    assert len(found) == 1
    assert found[0].label == "shot.png"


def test_compact_serialize_strips_base64() -> None:
    b64 = base64.b64encode(_TINY_PNG * 50).decode("ascii")
    att = ImageAttachment(mime_type="image/png", data_b64=b64, label="big.png")
    summary = _serialize_for_summary([{"role": "user", "content": build_user_content("See img", [att])}])
    assert "[user]: See img\n[image]" in summary
    assert b64 not in summary


def test_mcp_unwrap_tool_result_collects_images() -> None:
    from quartz.mcp.client import _unwrap_tool_result

    b64 = base64.b64encode(_TINY_PNG).decode("ascii")
    mcp_res = SimpleNamespace(
        isError=False,
        structuredContent=None,
        content=[
            SimpleNamespace(text="Screenshot taken"),
            SimpleNamespace(type="image", mimeType="image/png", data=b64),
        ],
    )
    sink: list[dict[str, str]] = []
    unwrapped = _unwrap_tool_result(mcp_res, image_sink=sink)
    assert unwrapped == ["Screenshot taken", {"type": "image", "mimeType": "image/png"}]
    assert sink == [{"mime_type": "image/png", "data": b64}]


async def test_kernel_view_image_and_loop_forwards_mid_turn(tmp_path: Path) -> None:
    from quartz.core.loop import agent_loop
    from quartz.kernel.client import KernelClient

    img_path = tmp_path / "shot.png"
    img_path.write_bytes(_TINY_PNG)

    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        res = await kernel.exec_cell("view_image('shot.png')")
        assert res.ok
        assert len(res.images) == 1
        assert res.images[0]["mime_type"] == "image/png"
        assert base64.b64decode(res.images[0]["data"]) == _TINY_PNG

        calls = [0]
        seen_messages: list[list[dict[str, object]]] = []

        from quartz.providers.base import CompletionResult, ToolCall, Usage

        class _DummyClient:
            async def complete(
                self, model: str, messages: list[dict[str, object]], tools: object = None, *, effort: str | None = None
            ) -> CompletionResult:
                del model, tools, effort
                calls[0] += 1
                seen_messages.append(list(messages))
                if calls[0] == 1:
                    return CompletionResult(
                        text="",
                        tool_calls=[
                            ToolCall(
                                id="call_1",
                                name="ipython",
                                arguments='{"code": "view_image(\'shot.png\')"}',
                            )
                        ],
                        usage=Usage(input_tokens=10, output_tokens=5),
                    )
                return CompletionResult(
                    text="I see the PNG.",
                    tool_calls=[],
                    usage=Usage(input_tokens=10, output_tokens=5),
                )

        dummy_client = _DummyClient()
        answer, _, _ = await agent_loop(
            dummy_client,  # type: ignore[arg-type]
            "m",
            "sys",
            [{"role": "user", "content": "check shot.png"}],
            kernel,
            stream=False,
        )
        assert answer == "I see the PNG."
        assert calls[0] == 2
        second_call_msgs = seen_messages[1]
        img_msgs = [m for m in second_call_msgs if m["role"] == "user" and isinstance(m["content"], list)]
        assert len(img_msgs) == 1
        img_msg = img_msgs[0]
        assert img_msg["content"][1]["type"] == "image_url"
    finally:
        kernel.close()


def test_load_image_file_rejects_fake_bytes(tmp_path: Path) -> None:
    fake = tmp_path / "fake.png"
    fake.write_bytes(b"not an image")
    with pytest.raises(ValueError, match="not a valid image/png"):
        load_image_file(fake)


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("a.jpg", b"\xff\xd8\xff\xe0data"),
        ("a.gif", b"GIF89a\x01\x00"),
        ("a.webp", b"RIFF\x00\x00\x00\x00WEBPVP8 "),
    ],
)
def test_load_image_file_accepts_magic(tmp_path: Path, name: str, data: bytes) -> None:
    p = tmp_path / name
    p.write_bytes(data)
    assert base64.b64decode(load_image_file(p).data_b64) == data


def test_load_image_file_too_large(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("quartz.media.MAX_IMAGE_BYTES", 10)
    p = tmp_path / "big.png"
    p.write_bytes(_TINY_PNG)
    with pytest.raises(ValueError, match="too large"):
        load_image_file(p)


def test_inline_mentions_quoted_and_delimited(tmp_path: Path) -> None:
    (tmp_path / "my shot.png").write_bytes(_TINY_PNG)
    (tmp_path / "b.png").write_bytes(_TINY_PNG)
    (tmp_path / "c.png").write_bytes(_TINY_PNG)
    found = extract_inline_image_mentions('see @"my shot.png" and (@b.png) then [@c.png] ok', tmp_path)
    assert sorted(f.label for f in found) == ["b.png", "c.png", "my shot.png"]
    found = extract_inline_image_mentions("see @'my shot.png'", tmp_path)
    assert [f.label for f in found] == ["my shot.png"]
    assert extract_inline_image_mentions("mail me@b.png", tmp_path) == []


_TINY_PDF = b"%PDF-1.4\n%%EOF\n"
_TINY_WAV = b"RIFF$\x00\x00\x00WAVEfmt \x10\x00\x00\x00"
_TINY_MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"


def test_load_media_file_all_modalities_and_wire_parts(tmp_path: Path) -> None:
    from quartz.core.compact import _content_tokens
    from quartz.media import load_media_file

    pdf_path = tmp_path / "report.pdf"
    pdf_path.write_bytes(_TINY_PDF)
    wav_path = tmp_path / "clip.wav"
    wav_path.write_bytes(_TINY_WAV)
    mp4_path = tmp_path / "demo.mp4"
    mp4_path.write_bytes(_TINY_MP4)
    img_path = tmp_path / "shot.png"
    img_path.write_bytes(_TINY_PNG)

    pdf_att = load_media_file(pdf_path)
    assert pdf_att.resolved_modality == "file"
    pdf_part = pdf_att.to_openai_part()
    assert pdf_part["type"] == "file"
    assert pdf_part["file"]["filename"] == "report.pdf"
    assert pdf_part["file"]["file_data"].startswith("data:application/pdf;base64,")

    wav_att = load_media_file(wav_path)
    assert wav_att.resolved_modality == "audio"
    wav_part = wav_att.to_openai_part()
    assert wav_part["type"] == "input_audio"
    assert wav_part["input_audio"]["format"] == "wav"
    assert base64.b64decode(wav_part["input_audio"]["data"]) == _TINY_WAV

    mp4_att = load_media_file(mp4_path)
    assert mp4_att.resolved_modality == "video"
    mp4_part = mp4_att.to_openai_part()
    assert mp4_part["type"] == "video_url"
    assert mp4_part["video_url"]["url"].startswith("data:video/mp4;base64,")

    img_att = load_media_file(img_path, detail="high")
    img_part = img_att.to_openai_part()
    assert img_part["image_url"]["detail"] == "high"

    content = build_user_content("analyze all", [img_att, wav_att, mp4_att, pdf_att])
    assert content_to_text(content) == "analyze all\n[image]\n[audio]\n[video]\n[file: report.pdf]"
    assert _content_tokens(content) >= 1000 + 2000 + 4000 + 3000


def test_load_media_file_rejects_bad_magic_and_unknown_ext(tmp_path: Path) -> None:
    from quartz.media import load_media_file

    bad_pdf = tmp_path / "fake.pdf"
    bad_pdf.write_bytes(b"not a pdf")
    with pytest.raises(ValueError, match="not a valid application/pdf"):
        load_media_file(bad_pdf)

    bad_wav = tmp_path / "fake.wav"
    bad_wav.write_bytes(b"not a wav")
    with pytest.raises(ValueError, match="not a valid audio/wav"):
        load_media_file(bad_wav)

    txt = tmp_path / "readme.txt"
    txt.write_text("plain text")
    with pytest.raises(ValueError, match="Unsupported media format"):
        load_media_file(txt)


def test_extract_inline_media_mentions_respects_allowed_modalities(tmp_path: Path) -> None:
    from quartz.core.images import extract_inline_media_mentions

    (tmp_path / "shot.png").write_bytes(_TINY_PNG)
    (tmp_path / "doc.pdf").write_bytes(_TINY_PDF)
    (tmp_path / "clip.wav").write_bytes(_TINY_WAV)
    (tmp_path / "demo.mp4").write_bytes(_TINY_MP4)
    (tmp_path / "main.py").write_text("x = 1\n")

    prompt = "Inspect @shot.png @doc.pdf @clip.wav @demo.mp4 @main.py"

    # Unknown model capabilities (None) -> conservative image-only default
    default_found = extract_inline_media_mentions(prompt, tmp_path, allowed_modalities=None)
    assert [a.label for a in default_found] == ["shot.png"]

    # Full 5-modality model (e.g. muse-ember-1.1 on OpenRouter) -> attaches all 4 media, leaves .py as text
    all_found = extract_inline_media_mentions(
        prompt,
        tmp_path,
        allowed_modalities=frozenset({"text", "image", "audio", "video", "file"}),
    )
    assert [a.label for a in all_found] == ["shot.png", "doc.pdf", "clip.wav", "demo.mp4"]


def test_prune_old_media_prunes_all_modalities() -> None:
    from quartz.core.images import prune_old_media

    msgs = [
        {"role": "user", "content": [{"type": "video_url", "video_url": {"url": "data:video/mp4;base64,AAA"}}]},
        {"role": "user", "content": [{"type": "input_audio", "input_audio": {"data": "BBB", "format": "wav"}}]},
        {
            "role": "user",
            "content": [
                {"type": "file", "file": {"filename": "a.pdf", "file_data": "data:application/pdf;base64,CCC"}}
            ],
        },
        {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,DDD"}}]},
    ]
    pruned = prune_old_media(msgs, keep_recent=2)
    assert pruned[0]["content"][0] == {"type": "text", "text": "[omitted older video]"}
    assert pruned[1]["content"][0] == {"type": "text", "text": "[omitted older audio]"}
    assert pruned[2]["content"][0]["type"] == "file"
    assert pruned[3]["content"][0]["type"] == "image_url"


def test_parse_model_detail_modalities_openrouter_and_opencode_go() -> None:
    from quartz.providers.openai import parse_model_detail

    or_detail = parse_model_detail(
        {
            "id": "meta/muse-ember-1.1",
            "context_length": 1048576,
            "architecture": {
                "input_modalities": ["text", "image", "video", "file", "audio"],
                "output_modalities": ["text"],
            },
        }
    )
    assert or_detail is not None
    assert or_detail.input_modalities == frozenset({"text", "image", "video", "file", "audio"})
    assert or_detail.input_mime_types is None

    oc_detail = parse_model_detail(
        {
            "id": "muse-ember-1.1",
            "type": "chat",
            "modalities": {
                "input": ["text", "image/jpeg", "image/png", "video/mp4", "application/pdf"],
                "output": ["text"],
            },
        }
    )
    assert oc_detail is not None
    assert oc_detail.input_modalities == frozenset({"text", "image", "video", "file"})
    assert oc_detail.input_mime_types == frozenset({"image/jpeg", "image/png", "video/mp4", "application/pdf"})


def test_openai_provider_video_as_file_rewriting_and_downgrade() -> None:
    from quartz.providers.base import ProviderCapabilities
    from quartz.providers.openai import OpenAIProvider

    msgs = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "describe"},
                {"type": "video_url", "video_url": {"url": "data:video/mp4;base64,AAAA"}},
            ],
        }
    ]
    or_client = OpenAIProvider(api_key="k", capabilities=ProviderCapabilities(video_as_file=False))
    assert or_client._prepare_messages(msgs)[0]["content"][1]["type"] == "video_url"

    oc_client = OpenAIProvider(api_key="k", capabilities=ProviderCapabilities(video_as_file=True))
    rewritten = oc_client._prepare_messages(msgs)
    assert rewritten[0]["content"][1] == {
        "type": "file",
        "file": {"filename": "video.mp4", "file_data": "data:video/mp4;base64,AAAA"},
    }
    # Original messages untouched
    assert msgs[0]["content"][1]["type"] == "video_url"

    # Auto-downgrade on 400 mentioning video_url
    assert or_client._maybe_downgrade_capabilities(
        400, "messages[0].content[1].type: content type video_url is not portable", {"messages": msgs}
    )
    assert or_client.capabilities.video_as_file is True


def test_check_media_support_warns_on_unsupported_modality_and_mime(monkeypatch: pytest.MonkeyPatch) -> None:
    from quartz.providers.openai import ModelDetails
    from quartz.providers.registry import _MODEL_DETAILS_CACHE, check_media_support, clear_effort_cache

    clear_effort_cache()
    monkeypatch.setattr(
        "quartz.providers.registry.resolve_provider_credentials",
        lambda prov: ("key", "https://opencode.ai/inference/go/openai/v1", "auth.json"),
    )
    _MODEL_DETAILS_CACHE[("opencode-go", "https://opencode.ai/inference/go/openai/v1")] = [
        ModelDetails(
            id="muse-ember-1.1",
            input_modalities=frozenset({"text", "image", "video", "file"}),
            input_mime_types=frozenset({"image/png", "video/mp4", "application/pdf"}),
        )
    ]
    try:
        assert check_media_support("opencode-go", "muse-ember-1.1", "video", "video/mp4") is None
        assert check_media_support("opencode-go", "muse-ember-1.1", "file", "application/pdf") is None
        warn_audio = check_media_support("opencode-go", "muse-ember-1.1", "audio", "audio/wav")
        assert warn_audio is not None and "audio" in warn_audio
        warn_mkv = check_media_support("opencode-go", "muse-ember-1.1", "video", "video/x-matroska")
        assert warn_mkv is not None and "video/x-matroska" in warn_mkv
        # Unknown model -> never warns
        assert check_media_support("opencode-go", "unknown-model", "audio", "audio/wav") is None
    finally:
        clear_effort_cache()


async def test_kernel_view_media_forwards_pdf_mid_turn(tmp_path: Path) -> None:
    from quartz.core.loop import agent_loop
    from quartz.kernel.client import KernelClient
    from quartz.providers.base import CompletionResult, ToolCall, Usage

    pdf_path = tmp_path / "doc.pdf"
    pdf_path.write_bytes(_TINY_PDF)

    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        res = await kernel.exec_cell("view_media('doc.pdf')")
        assert res.ok
        assert len(res.images) == 1
        assert res.images[0]["mime_type"] == "application/pdf"
        assert res.images[0]["modality"] == "file"

        calls = [0]
        seen_messages: list[list[dict[str, object]]] = []

        class _DummyClient:
            async def complete(
                self,
                model: str,
                messages: list[dict[str, object]],
                tools: object = None,
                *,
                effort: str | None = None,
            ) -> CompletionResult:
                del model, tools, effort
                calls[0] += 1
                seen_messages.append(list(messages))
                if calls[0] == 1:
                    return CompletionResult(
                        text="",
                        tool_calls=[
                            ToolCall(
                                id="call_1",
                                name="ipython",
                                arguments='{"code": "view_media(\'doc.pdf\')"}',
                            )
                        ],
                        usage=Usage(input_tokens=10, output_tokens=5),
                    )
                return CompletionResult(
                    text="Read the PDF.",
                    tool_calls=[],
                    usage=Usage(input_tokens=10, output_tokens=5),
                )

        answer, _, _ = await agent_loop(
            _DummyClient(),  # type: ignore[arg-type]
            "m",
            "sys",
            [{"role": "user", "content": "check doc.pdf"}],
            kernel,
            stream=False,
        )
        assert answer == "Read the PDF."
        media_msgs = [m for m in seen_messages[1] if m["role"] == "user" and isinstance(m["content"], list)]
        assert len(media_msgs) == 1
        part = media_msgs[0]["content"][1]
        assert part["type"] == "file"
        assert part["file"]["filename"] == "doc.pdf"
    finally:
        kernel.close()


def test_rewrite_pasted_media_paths_drag_drop_and_file_manager_copy(tmp_path: Path) -> None:
    from quartz.core.images import rewrite_pasted_media_paths

    shot = tmp_path / "shot.png"
    shot.write_bytes(_TINY_PNG)
    spaced = tmp_path / "My Video 1.mp4"
    spaced.write_bytes(_TINY_MP4)
    pdf = tmp_path / "report.pdf"
    pdf.write_bytes(_TINY_PDF)
    code = tmp_path / "main.py"
    code.write_text("print(1)\n")

    # 1. Single shell-quoted drag-and-drop path with spaces
    res = rewrite_pasted_media_paths(f"'{spaced}'", tmp_path)
    assert res is not None
    assert res[0] == '@"My Video 1.mp4" '

    # 2. Multiple shell-quoted drag-and-drop paths
    res = rewrite_pasted_media_paths(f"'{shot}' '{pdf}'", tmp_path)
    assert res is not None
    assert res[0] == "@shot.png @report.pdf "

    # 3. file:// URI with percent-encoded spaces (file manager Ctrl+C -> Ctrl+Shift+V)
    uri = f"file://{spaced.as_posix().replace(' ', '%20')}\nfile://{pdf.as_posix()}"
    res = rewrite_pasted_media_paths(uri, tmp_path)
    assert res is not None
    assert res[0] == '@"My Video 1.mp4" @report.pdf '

    # 4. Backslash-escaped spaces (terminal drag-and-drop)
    escaped = str(spaced).replace(" ", "\\ ")
    res = rewrite_pasted_media_paths(escaped, tmp_path)
    assert res is not None
    assert res[0] == '@"My Video 1.mp4" '

    # 5. Normal prose / code / non-media file paths are NOT rewritten
    assert rewrite_pasted_media_paths("hello world", tmp_path) is None
    assert rewrite_pasted_media_paths(str(code), tmp_path) is None
    assert rewrite_pasted_media_paths(f"{shot} and some text", tmp_path) is None


def test_native_dock_paste_rewrites_media_and_clipboard_image(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from quartz.media import MediaAttachment
    from quartz.tui.native_dock import NativeDock
    from quartz.tui.native_keys import KeyEvent, PasteEvent

    video = tmp_path / "demo clip.mp4"
    video.write_bytes(_TINY_MP4)

    rt = SimpleNamespace(
        cwd=tmp_path,
        provider_name="openrouter",
        model="meta/muse-ember-1.1",
        pending_images=[],
        kernel=None,
    )
    dock = NativeDock(rt)  # type: ignore[arg-type]

    # Drag-and-drop / Ctrl+Shift+V paste rewrites to @"demo clip.mp4"
    dock.dispatch_event(PasteEvent(f"'{video}'"))
    assert dock._editor.text == '@"demo clip.mp4" '

    # Ctrl+V with a clipboard image queues it into rt.pending_images
    fake_img = MediaAttachment(
        mime_type="image/png",
        data_b64=base64.b64encode(_TINY_PNG).decode("ascii"),
        label="clipboard.png",
        modality="image",
    )
    monkeypatch.setattr("quartz.tui.clipboard.read_clipboard_image", lambda: fake_img)
    dock.dispatch_event(KeyEvent("ctrl+v"))
    assert len(rt.pending_images) == 1
    assert rt.pending_images[0].label == "clipboard.png"
