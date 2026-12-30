package providers

import (
	"crypto/rand"
	"encoding/hex"
	"fmt"
	"net/http"
	"os"
	"sort"
	"strings"

	"github.com/danielwijaya93/quartz/internal/auth"
)

// DefaultContextTokens is the fallback context window size when unknown.
const DefaultContextTokens = 128_000

// ProviderSpec holds static metadata and defaults for a supported provider.
type ProviderSpec struct {
	Name                 string
	Label                string
	BaseURL              string
	DefaultModel         string
	DefaultEffort        string
	Models               []string
	Efforts              []string
	DefaultContextTokens int
	IdentifyClient       bool
	SessionHeader        string
	Capabilities         ProviderCapabilities
}

// DefaultModelContextTokens contains static offline context-window sizes.
var DefaultModelContextTokens = map[string]int{
	"gpt-4.1":                     1_047_576,
	"gpt-4.1-mini":                1_047_576,
	"o3":                          200_000,
	"o4-mini":                     200_000,
	"anthropic/claude-sonnet-4":   200_000,
	"openai/gpt-4.1":              1_047_576,
	"google/gemini-2.5-flash":     1_048_576,
	"deepseek-chat":               64_000,
	"deepseek-reasoner":           64_000,
	"deepseek-flash":              1_048_576,
	"deepseek-v4-pro":             1_048_576,
	"glm-5.3":                     1_000_000,
	"deepseek/deepseek-chat":      163_840,
	"deepseek/deepseek-flash":     163_840,
	"meta/muse-ember":             1_048_576,
}

// DefaultProviders returns the built-in catalog of supported providers.
func DefaultProviders() map[string]ProviderSpec {
	return map[string]ProviderSpec{
		"openrouter": {
			Name:                 "openrouter",
			Label:                "OpenRouter (API Key)",
			BaseURL:              "https://openrouter.ai/api/v1",
			DefaultModel:         "anthropic/claude-sonnet-4",
			DefaultEffort:        "medium",
			Models:               []string{"anthropic/claude-sonnet-4", "openai/gpt-4.1", "google/gemini-2.5-flash"},
			Efforts:              []string{"low", "medium", "high"},
			DefaultContextTokens: 128_000,
			Capabilities: ProviderCapabilities{
				ReasoningEffort:     true,
				OpenRouterReasoning: true,
				StreamOptions:       true,
				Vision:              true,
			},
		},
		"openai": {
			Name:                 "openai",
			Label:                "OpenAI (API Key)",
			BaseURL:              "https://api.openai.com/v1",
			DefaultModel:         "gpt-4.1",
			DefaultEffort:        "medium",
			Models:               []string{"gpt-4.1", "gpt-4.1-mini", "o4-mini", "o3"},
			Efforts:              []string{"low", "medium", "high"},
			DefaultContextTokens: 128_000,
			Capabilities: ProviderCapabilities{
				ReasoningEffort: true,
				StreamOptions:   true,
				Vision:          true,
			},
		},
		"deepseek": {
			Name:                 "deepseek",
			Label:                "DeepSeek (API Key)",
			BaseURL:              "https://api.deepseek.com",
			DefaultModel:         "deepseek-flash",
			DefaultEffort:        "high",
			Models:               []string{"deepseek-chat", "deepseek-reasoner", "deepseek-flash"},
			Efforts:              []string{"low", "high", "max"},
			DefaultContextTokens: 128_000,
			Capabilities: ProviderCapabilities{
				ReasoningEffort: true,
				StreamOptions:   true,
				Vision:          false,
			},
		},
		"opencode-go": {
			Name:                 "opencode-go",
			Label:                "OpenCode Go (API Key)",
			BaseURL:              "https://opencode.ai/inference/go/openai/v1",
			DefaultModel:         "glm-5.3",
			DefaultEffort:        "medium",
			Efforts:              []string{"low", "medium", "high", "max"},
			DefaultContextTokens: 1_000_000,
			IdentifyClient:       true,
			SessionHeader:        "x-opencode-session",
			Capabilities: ProviderCapabilities{
				ReasoningEffort: true,
				StreamOptions:   true,
				Vision:          true,
			},
		},
		"custom": {
			Name:                 "custom",
			Label:                "Custom OpenAI-Compatible (API Key)",
			BaseURL:              "",
			DefaultModel:         "gpt-4.1",
			DefaultEffort:        "medium",
			Efforts:              []string{"low", "medium", "high"},
			DefaultContextTokens: 128_000,
			Capabilities: ProviderCapabilities{
				ReasoningEffort: true,
				StreamOptions:   true,
				Vision:          true,
			},
		},
	}
}

// Registry resolves providers, credentials, models, and effort defaults from
// Settings + AuthStore + environment variables.
type Registry struct {
	settings   auth.Settings
	store      *auth.Store
	specs      map[string]ProviderSpec
	httpClient *http.Client
}

// NewRegistry creates a Registry populated with built-in providers plus any
// custom providers defined in settings.
func NewRegistry(settings auth.Settings, store *auth.Store) *Registry {
	specs := DefaultProviders()
	for name, cp := range settings.CustomProviders {
		norm := strings.TrimSpace(name)
		if norm == "" {
			continue
		}
		specs[norm] = ProviderSpec{
			Name:                 norm,
			Label:                norm + " (Custom)",
			BaseURL:              strings.TrimRight(strings.TrimSpace(cp.BaseURL), "/"),
			DefaultModel:         strings.TrimSpace(cp.DefaultModel),
			DefaultEffort:        strings.TrimSpace(cp.DefaultEffort),
			Models:               append([]string(nil), cp.Models...),
			Efforts:              []string{"low", "medium", "high"},
			DefaultContextTokens: DefaultContextTokens,
			Capabilities: ProviderCapabilities{
				ReasoningEffort: true,
				StreamOptions:   true,
				Vision:          true,
			},
		}
	}
	return &Registry{
		settings: settings,
		store:    store,
		specs:    specs,
	}
}

// SetHTTPClient sets a shared HTTP client for resolved providers (useful in tests).
func (r *Registry) SetHTTPClient(client *http.Client) {
	r.httpClient = client
}

// Spec returns the ProviderSpec for providerName if registered.
func (r *Registry) Spec(providerName string) (ProviderSpec, bool) {
	spec, ok := r.specs[strings.TrimSpace(providerName)]
	return spec, ok
}

// ListProviders returns all registered provider specs sorted by name.
func (r *Registry) ListProviders() []ProviderSpec {
	names := make([]string, 0, len(r.specs))
	for name := range r.specs {
		names = append(names, name)
	}
	sort.Strings(names)
	out := make([]ProviderSpec, 0, len(names))
	for _, name := range names {
		out = append(out, r.specs[name])
	}
	return out
}

// Resolve constructs a Provider and resolves the effective modelID from
// explicit arguments, Settings defaults, AuthStore, and environment fallbacks.
func (r *Registry) Resolve(providerName, modelID string) (Provider, string, error) {
	name := strings.TrimSpace(providerName)
	if name == "" {
		name = strings.TrimSpace(r.settings.DefaultProvider)
	}
	if name == "" {
		name = "openrouter"
	}

	spec, ok := r.specs[name]
	if !ok {
		return nil, "", fmt.Errorf("providers: unknown provider %q", name)
	}

	model := strings.TrimSpace(modelID)
	if model == "" && (strings.TrimSpace(providerName) == "" || name == strings.TrimSpace(r.settings.DefaultProvider)) {
		model = strings.TrimSpace(r.settings.DefaultModel)
	}
	if model == "" {
		model = spec.DefaultModel
	}
	if model == "" {
		return nil, "", fmt.Errorf("providers: no model specified for provider %q", name)
	}

	var apiKey, baseURL string
	if r.store != nil {
		apiKey, baseURL, _ = r.store.ResolveAPIKey(name)
	} else {
		for _, envName := range auth.ProviderEnvVars(name) {
			if val := strings.TrimSpace(os.Getenv(envName)); val != "" {
				apiKey = val
				break
			}
		}
	}

	// Custom provider inline api_key / api_key_env fallbacks.
	if cp, isCustom := r.settings.CustomProviders[name]; isCustom {
		if apiKey == "" && strings.TrimSpace(cp.APIKeyEnv) != "" {
			apiKey = strings.TrimSpace(os.Getenv(strings.TrimSpace(cp.APIKeyEnv)))
		}
		if apiKey == "" && strings.TrimSpace(cp.APIKey) != "" {
			apiKey = strings.TrimSpace(cp.APIKey)
		}
		if baseURL == "" {
			baseURL = strings.TrimSpace(cp.BaseURL)
		}
	}

	if baseURL == "" {
		baseURL = spec.BaseURL
	}
	if baseURL == "" {
		return nil, "", fmt.Errorf("providers: no base_url configured for provider %q", name)
	}
	if apiKey == "" && name != "custom" {
		return nil, "", fmt.Errorf("providers: no API key configured for provider %q", name)
	}

	caps := spec.Capabilities
	var extraHeaders map[string]string
	if spec.IdentifyClient {
		extraHeaders = map[string]string{
			"User-Agent": "quartz/2.0.0",
		}
		if spec.SessionHeader != "" {
			var b [16]byte
			_, _ = rand.Read(b[:])
			extraHeaders[spec.SessionHeader] = "quartz-" + hex.EncodeToString(b[:])
		}
	}
	client := NewOpenAIClient(OpenAIConfig{
		Name:         name,
		APIKey:       apiKey,
		BaseURL:      baseURL,
		HTTPClient:   r.httpClient,
		ExtraHeaders: extraHeaders,
		Capabilities: &caps,
	})
	return client, model, nil
}

// ResolveEffort returns the effective reasoning effort for providerName.
func (r *Registry) ResolveEffort(providerName, override string) string {
	if e := strings.TrimSpace(override); e != "" {
		return e
	}
	if e := strings.TrimSpace(r.settings.DefaultEffort); e != "" {
		return e
	}
	name := strings.TrimSpace(providerName)
	if name == "" {
		name = strings.TrimSpace(r.settings.DefaultProvider)
	}
	if spec, ok := r.specs[name]; ok {
		return spec.DefaultEffort
	}
	return ""
}

// ResolveContextTokens returns the static context window size for (providerName, modelID).
func (r *Registry) ResolveContextTokens(providerName, modelID string) int {
	if n, ok := DefaultModelContextTokens[strings.TrimSpace(modelID)]; ok {
		return n
	}
	name := strings.TrimSpace(providerName)
	if name == "" {
		name = strings.TrimSpace(r.settings.DefaultProvider)
	}
	if spec, ok := r.specs[name]; ok && spec.DefaultContextTokens > 0 {
		return spec.DefaultContextTokens
	}
	return DefaultContextTokens
}
