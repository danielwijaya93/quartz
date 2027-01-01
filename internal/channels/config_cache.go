package channels

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"sync"
)

// configFileSig is a portable stat fingerprint for a JSON config file. It
// mirrors the Python load_settings cache (mtime, size, inode) closely enough
// for change detection without platform-specific stat fields.
type configFileSig struct {
	exists  bool
	size    int64
	modNano int64
}

// boolConfigCache reads boolean keys from a JSON config file (default
// ~/.quartz/config.json, honouring QUARTZ_CONFIG_FILE) and re-reads the file
// only when its stat signature changes. A missing/unreadable/corrupt file
// keeps the last successfully parsed values, falling back to the caller's
// default before the first successful load.
type boolConfigCache struct {
	mu     sync.Mutex
	path   string
	sig    configFileSig
	values map[string]any
	loaded bool
}

func defaultConfigJSONPath() string {
	if override := strings.TrimSpace(os.Getenv("QUARTZ_CONFIG_FILE")); override != "" {
		return override
	}
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		return filepath.Join(".quartz", "config.json")
	}
	return filepath.Join(home, ".quartz", "config.json")
}

func newBoolConfigCache(path string) *boolConfigCache {
	if strings.TrimSpace(path) == "" {
		path = defaultConfigJSONPath()
	}
	return &boolConfigCache{path: path}
}

// Bool returns the boolean value for key, re-reading the file when its stat
// signature changed since the last successful load.
func (c *boolConfigCache) Bool(key string, def bool) bool {
	c.mu.Lock()
	defer c.mu.Unlock()

	sig := statFileSig(c.path)
	if c.loaded && sig == c.sig {
		return c.lookup(key, def)
	}
	data, err := os.ReadFile(c.path)
	if err != nil {
		return c.lookup(key, def)
	}
	var raw map[string]any
	if err := json.Unmarshal(data, &raw); err != nil {
		return c.lookup(key, def)
	}
	c.sig = sig
	c.values = raw
	c.loaded = true
	return c.lookup(key, def)
}

func (c *boolConfigCache) lookup(key string, def bool) bool {
	if !c.loaded {
		return def
	}
	v, ok := c.values[key]
	if !ok {
		return def
	}
	return coerceConfigBool(v, def)
}

// coerceConfigBool mirrors Python _coerce_bool: bools pass through, strings
// accept 1/true/yes/on and 0/false/no/off (case-insensitive), anything else
// yields def.
func coerceConfigBool(v any, def bool) bool {
	switch value := v.(type) {
	case bool:
		return value
	case string:
		switch strings.ToLower(strings.TrimSpace(value)) {
		case "1", "true", "yes", "on":
			return true
		case "0", "false", "no", "off":
			return false
		}
	}
	return def
}

func statFileSig(path string) configFileSig {
	info, err := os.Stat(path)
	if err != nil {
		return configFileSig{}
	}
	return configFileSig{exists: true, size: info.Size(), modNano: info.ModTime().UnixNano()}
}
