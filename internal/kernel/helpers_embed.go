package kernel

import (
	"crypto/sha256"
	"embed"
	"encoding/base64"
	"encoding/hex"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
)

//go:embed helpers_py/*.py
var embeddedHelpersFS embed.FS

var (
	helpersDirMu     sync.Mutex
	cachedHelpersDir string
)

// helpersContentHash returns the first 12 hex characters of the SHA-256 over
// all embedded Python helper filenames and contents in deterministic order.
func helpersContentHash() (string, error) {
	entries, err := fs.ReadDir(embeddedHelpersFS, "helpers_py")
	if err != nil {
		return "", fmt.Errorf("kernel: read embedded helpers dir: %w", err)
	}
	names := make([]string, 0, len(entries))
	for _, e := range entries {
		if !e.IsDir() {
			names = append(names, e.Name())
		}
	}
	sort.Strings(names)

	h := sha256.New()
	for _, name := range names {
		data, err := embeddedHelpersFS.ReadFile("helpers_py/" + name)
		if err != nil {
			return "", fmt.Errorf("kernel: read embedded helper %s: %w", name, err)
		}
		_, _ = h.Write([]byte(name))
		_, _ = h.Write([]byte{0})
		_, _ = h.Write(data)
		_, _ = h.Write([]byte{0})
	}
	return hex.EncodeToString(h.Sum(nil))[:12], nil
}

// EnsureHelpersDir materializes the embedded Python cell helpers once per
// binary content hash into:
//
//	<UserCacheDir>/quartz-go/helpers-<sha256[:12]>/quartz/kernel/helpers/
//
// with empty __init__.py package markers in quartz/ and quartz/kernel/ so
// `import quartz.kernel.helpers` works cleanly without the Python quartz
// package installed. It returns the root directory to prepend to PYTHONPATH.
func EnsureHelpersDir() (string, error) {
	helpersDirMu.Lock()
	defer helpersDirMu.Unlock()

	if cachedHelpersDir != "" {
		if info, err := os.Stat(filepath.Join(cachedHelpersDir, ".ready")); err == nil && !info.IsDir() {
			return cachedHelpersDir, nil
		}
		cachedHelpersDir = ""
	}

	rootDir, err := materializeHelpersDir()
	if err != nil {
		return "", err
	}
	cachedHelpersDir = rootDir
	return rootDir, nil
}

func materializeHelpersDir() (string, error) {
	cacheBase, err := os.UserCacheDir()
	if err != nil {
		return "", fmt.Errorf("kernel: resolve user cache dir: %w", err)
	}
	hash12, err := helpersContentHash()
	if err != nil {
		return "", err
	}

	rootDir := filepath.Join(cacheBase, "quartz-go", "helpers-"+hash12)
	sentinel := filepath.Join(rootDir, ".ready")
	if info, err := os.Stat(sentinel); err == nil && !info.IsDir() {
		return rootDir, nil
	}
	pkgDir := filepath.Join(rootDir, "quartz", "kernel", "helpers")
	if err := os.MkdirAll(pkgDir, 0o755); err != nil {
		return "", fmt.Errorf("kernel: create helpers dir: %w", err)
	}

	// Empty __init__.py markers so `import quartz.kernel.helpers` resolves cleanly.
	for _, initPath := range []string{
		filepath.Join(rootDir, "quartz", "__init__.py"),
		filepath.Join(rootDir, "quartz", "kernel", "__init__.py"),
	} {
		if err := writeFileAtomic(initPath, nil, 0o644); err != nil {
			return "", fmt.Errorf("kernel: write package marker %s: %w", initPath, err)
		}
	}

	entries, err := fs.ReadDir(embeddedHelpersFS, "helpers_py")
	if err != nil {
		return "", fmt.Errorf("kernel: read embedded helpers dir: %w", err)
	}
	for _, e := range entries {
		if e.IsDir() {
			continue
		}
		data, err := embeddedHelpersFS.ReadFile("helpers_py/" + e.Name())
		if err != nil {
			return "", fmt.Errorf("kernel: read embedded helper %s: %w", e.Name(), err)
		}
		dest := filepath.Join(pkgDir, e.Name())
		if err := writeFileAtomic(dest, data, 0o644); err != nil {
			return "", fmt.Errorf("kernel: write helper %s: %w", dest, err)
		}
	}
	if err := writeFileAtomic(sentinel, []byte(hash12+"\n"), 0o644); err != nil {
		return "", fmt.Errorf("kernel: write sentinel %s: %w", sentinel, err)
	}

	return rootDir, nil
}

func writeFileAtomic(path string, data []byte, perm os.FileMode) error {
	dir := filepath.Dir(path)
	tmp, err := os.CreateTemp(dir, ".quartz-helper-*.tmp")
	if err != nil {
		return err
	}
	tmpName := tmp.Name()
	cleanup := true
	defer func() {
		if cleanup {
			_ = os.Remove(tmpName)
		}
	}()
	if len(data) > 0 {
		if _, err := tmp.Write(data); err != nil {
			_ = tmp.Close()
			return err
		}
	}
	if err := tmp.Chmod(perm); err != nil {
		_ = tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	if err := os.Rename(tmpName, path); err != nil {
		return err
	}
	cleanup = false
	return nil
}

// buildCellScript wraps user cell code with a compact bootstrap prelude that
// injects the embedded Quartz helpers into globals, wires attach/attach_file
// and view_image to the per-cell sidecar JSONL files, and executes user code
// via compile(..., "<cell>", "exec") so traceback line numbers stay exact.
func buildCellScript(userCode string) string {
	encoded := base64.StdEncoding.EncodeToString([]byte(userCode))
	return cellBootstrapPrelude + "\n_quartz_exec_cell(\"" + encoded + "\")\n"
}

// prependPythonPath returns env with helpersRoot prepended to PYTHONPATH.
func prependPythonPath(env []string, helpersRoot string) []string {
	const prefix = "PYTHONPATH="
	out := make([]string, 0, len(env)+1)
	existing := ""
	for _, entry := range env {
		if strings.HasPrefix(entry, prefix) {
			existing = strings.TrimPrefix(entry, prefix)
			continue
		}
		out = append(out, entry)
	}
	combined := helpersRoot
	if existing != "" {
		combined = helpersRoot + string(os.PathListSeparator) + existing
	}
	return append(out, prefix+combined)
}

const cellBootstrapPrelude = `def _quartz_bootstrap():
    import asyncio as _asyncio, base64 as _b64, json as _json, mimetypes as _mt, os as _os, re as _re, shutil as _shutil, sys as _sys, time as _time
    from pathlib import Path as _Path

    _g = globals()
    _g.setdefault("Path", _Path)
    _g.setdefault("os", _os)
    _g.setdefault("sys", _sys)
    _g.setdefault("json", _json)
    _g.setdefault("re", _re)
    _g.setdefault("asyncio", _asyncio)
    _g.setdefault("time", _time)
    _g.setdefault("shutil", _shutil)
    _g.setdefault("gather", _asyncio.gather)

    _attach_file_env = _os.environ.get("QUARTZ_CELL_ATTACH_FILE", "")
    _image_file_env = _os.environ.get("QUARTZ_CELL_IMAGE_FILE", "")

    def _append_jsonl(_target, _obj):
        if not _target:
            return
        with open(_target, "a", encoding="utf-8") as _fh:
            _fh.write(_json.dumps(_obj) + "\n")

    def _guess_image_mime(_p):
        _suf = _p.suffix.lower()
        _known = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".gif": "image/gif",
            ".webp": "image/webp",
            ".svg": "image/svg+xml",
            ".bmp": "image/bmp",
        }
        if _suf in _known:
            return _known[_suf]
        _guessed, _ = _mt.guess_type(str(_p))
        return _guessed or "application/octet-stream"

    def _bridge_attach(path, label=None):
        _p = _Path(path).expanduser().resolve()
        if not _p.exists():
            raise FileNotFoundError(f"No such file: {path}")
        if _p.is_dir():
            raise IsADirectoryError(f"Expected a file, got a directory: {path}")
        if not _p.is_file():
            raise OSError(f"Not a regular file: {path}")
        _name = label.strip() if label and label.strip() else _p.name
        _size = _p.stat().st_size
        _mime, _ = _mt.guess_type(str(_p))
        _mime = _mime or "application/octet-stream"
        _append_jsonl(_attach_file_env, {
            "path": str(_p),
            "name": _name,
            "mime_type": _mime,
            "size": _size,
        })
        return f"Attached {_name} ({_mime}, {_size} B) for download"

    _MAX_IMAGE_BYTES = 10 * 1024 * 1024

    def _bridge_view_image(path):
        _p = _Path(path).expanduser().resolve()
        if not _p.exists():
            raise FileNotFoundError(f"No such file: {path}")
        if not _p.is_file():
            raise OSError(f"Not a regular file: {path}")
        _size = _p.stat().st_size
        if _size > _MAX_IMAGE_BYTES:
            raise ValueError(f"Image too large ({_size} bytes; max {_MAX_IMAGE_BYTES} bytes): {path}")
        _raw = _p.read_bytes()
        _mime = _guess_image_mime(_p)
        _append_jsonl(_image_file_env, {
            "mime_type": _mime,
            "data_b64": _b64.b64encode(_raw).decode("ascii"),
            "label": _p.name,
        })
        return f"Attached {_p.name} ({_mime}) for viewing"

    _optional_imports = [
        ("quartz.kernel.helpers.scratch", ("scratch",)),
        ("quartz.kernel.helpers.fs", ("ls", "find", "read", "edit", "write", "outline")),
        ("quartz.kernel.helpers.search", ("rg",)),
        ("quartz.kernel.helpers.skills", ("find_skills",)),
        ("quartz.kernel.helpers.env", ("env_info", "now")),
        ("quartz.kernel.helpers.todo", ("update_todo", "_set_todo_rpc")),
        ("quartz.kernel.helpers._bridge", ("bash", "bash_jobs", "jobs", "job_output", "wait_job", "kill_job", "cron", "cron_list", "cron_cancel", "mcp", "BashResult", "BashHandle", "bridge_update_todo")),
    ]
    for _mod_name, _attrs in _optional_imports:
        try:
            _mod = __import__(_mod_name, fromlist=list(_attrs))
        except Exception:
            continue
        for _attr in _attrs:
            _fn = getattr(_mod, _attr, None)
            if _fn is not None:
                _g[_attr] = _fn

    if "_set_todo_rpc" in _g and "bridge_update_todo" in _g and _os.environ.get("QUARTZ_BRIDGE_SOCK"):
        _g["_set_todo_rpc"](_g["bridge_update_todo"])
    _g.pop("_set_todo_rpc", None)
    _g.pop("bridge_update_todo", None)

    _g["attach"] = _bridge_attach
    _g["attach_file"] = _bridge_attach
    _g["view_image"] = _bridge_view_image
    if "read" in _g:
        _g.setdefault("view", _g["read"])
    if "edit" in _g:
        _g.setdefault("multi_edit", _g["edit"])

    # Load user custom helpers (~/.quartz/helpers/*.py and .quartz/helpers/*.py).
    try:
        from quartz.kernel.helpers.loader import load_helpers as _load_helpers
        _loaded = _load_helpers(cwd=_Path.cwd(), include_builtin_metadata=False)
        for _hname, _hfn in _loaded.functions.items():
            if _hname not in _g:
                _g[_hname] = _hfn
    except Exception:
        pass

_quartz_bootstrap()
del _quartz_bootstrap

def _quartz_exec_cell(_b64_code):
    import ast as _ast, asyncio as _asyncio, base64 as _b64, inspect as _inspect
    _src = _b64.b64decode(_b64_code).decode("utf-8")
    _tree = _ast.parse(_src, "<cell>", "exec")
    _last_expr = None
    if _tree.body and isinstance(_tree.body[-1], _ast.Expr):
        _last_expr = _ast.Expression(_tree.body.pop().value)
    _g = globals()
    _flags = getattr(_ast, "PyCF_ALLOW_TOP_LEVEL_AWAIT", 0)

    def _run_code(_code_obj):
        _res = eval(_code_obj, _g, _g)
        if _inspect.iscoroutine(_res):
            return _asyncio.run(_res)
        return _res

    if _tree.body:
        _exec_obj = compile(_tree, "<cell>", "exec", flags=_flags, dont_inherit=True)
        _run_code(_exec_obj)
    if _last_expr is not None:
        _eval_obj = compile(_last_expr, "<cell>", "eval", flags=_flags, dont_inherit=True)
        _val = _run_code(_eval_obj)
        if _val is not None:
            print(_val if isinstance(_val, str) else repr(_val))
`
