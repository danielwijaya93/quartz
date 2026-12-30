package quartz

import "embed"

// EmbeddedDocs bundles Quartz's core operational documentation directly into
// the standalone Go binary so `quartz docs` works on every machine without a
// local source checkout.
//
//go:embed README.md docs/CHANNEL_MAINTENANCE.md docs/SECURITY_MODEL.md docs/STALWART_SETUP.md
var EmbeddedDocs embed.FS
