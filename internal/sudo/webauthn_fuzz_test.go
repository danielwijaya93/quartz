package sudo

import (
	"encoding/json"
	"testing"
)

func FuzzCBORDecode(f *testing.F) {
	seeds := [][]byte{
		{},
		{0x00},                          // uint 0
		{0x20},                          // -1
		{0x43, 0x01, 0x02, 0x03},        // bytes(3)
		{0x65, 'h', 'e', 'l', 'l', 'o'}, // text("hello")
		{0x82, 0x01, 0x02},              // [1, 2]
		{0xa1, 0x01, 0x02},              // {1: 2}
		{0xf5},                          // true
		{0xf6},                          // null
		{0x1b, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff}, // max uint64
		{0x9f, 0xff},                   // indefinite array
		{0xbf, 0xff},                   // indefinite map
		{0xa2, 0x01, 0x02, 0x03, 0x26}, // COSE-like map
	}
	for _, s := range seeds {
		f.Add(s)
	}
	f.Fuzz(func(_ *testing.T, data []byte) {
		val, err := CBORDecode(data)
		if err != nil {
			return
		}
		if m, ok := val.(map[any]any); ok {
			_, _, _ = CoseKeyToPEM(m)
		}
	})
}

func FuzzVerifyRegistration(f *testing.F) {
	seeds := [][]byte{
		[]byte(`{}`),
		[]byte(`{"id":"abc","response":{"clientDataJSON":"e30","attestationObject":"oA"}}`),
		[]byte(`{"id":"abc","response":{"clientDataJSON":"!!!","attestationObject":"!!!"}}`),
	}
	for _, s := range seeds {
		f.Add(s)
	}
	f.Fuzz(func(_ *testing.T, raw []byte) {
		var m map[string]any
		if err := json.Unmarshal(raw, &m); err != nil {
			return
		}
		_, _ = VerifyRegistration(m, "challenge", "example.com", "https://example.com", "key")
		_, _ = VerifyAssertion(m, nil, "challenge", "example.com", "https://example.com")
	})
}
