package main

import (
	"context"
	"os"
	"os/exec"
	"strings"

	"github.com/danielwijaya93/quartz/internal/acp"
	"github.com/danielwijaya93/quartz/internal/channels"
	"github.com/danielwijaya93/quartz/internal/jmap"
)

func resolveQuartzServeArgv(cfg channels.GatewayConfig) []string {
	if strings.TrimSpace(cfg.ACPAgent) != "" {
		return strings.Fields(cfg.ACPAgent)
	}
	bin := "quartz"
	if resolved, err := exec.LookPath("quartz"); err == nil && resolved != "" {
		bin = resolved
	}
	argv := []string{bin, "acp-serve"}
	if strings.TrimSpace(cfg.Cwd) != "" {
		argv = append(argv, "--cwd", cfg.Cwd)
	}
	if strings.TrimSpace(cfg.Provider) != "" {
		argv = append(argv, "--provider", cfg.Provider)
	}
	if strings.TrimSpace(cfg.Model) != "" {
		argv = append(argv, "--model", cfg.Model)
	}
	if strings.TrimSpace(cfg.Effort) != "" {
		argv = append(argv, "--effort", cfg.Effort)
	}
	return argv
}

func newACPTurnHandler(cfg channels.GatewayConfig, argvOverride []string, useConfigMode bool) channels.TurnHandler {
	cwd := cfg.Cwd
	if cwd == "" {
		cwd, _ = os.Getwd()
	}
	acpCfg := acp.LoadConfig("")
	var opts []acp.ManagerOption
	if len(argvOverride) > 0 {
		opts = append(opts, acp.WithCommandArgv(argvOverride))
	}
	mgr := acp.NewManager(cwd, &acpCfg, opts...)
	if cfg.WakeSink != nil {
		mgr.SetBackgroundWakeHandler(cfg.WakeSink.Emit)
	}

	var settings *acp.SessionSettings
	if useConfigMode && acpCfg.Mode != "" {
		settings = &acp.SessionSettings{Mode: acpCfg.Mode}
	}

	return func(ctx context.Context, req channels.TurnRequest) (channels.TurnResponse, error) {
		blocks := make([]map[string]any, 0, 2+len(req.Images))
		if req.Message.BackgroundWake {
			// Internal marker block: lets the agent short-circuit empty
			// wakes (nothing pending) without spending a model turn.
			blocks = append(blocks, map[string]any{
				"type": "text",
				"text": "quartz-internal-wake",
			})
		}
		if strings.TrimSpace(req.Prompt) != "" {
			blocks = append(blocks, map[string]any{
				"type": "text",
				"text": req.Prompt,
			})
		}
		for _, img := range req.Images {
			if img.DataBase64 == "" {
				continue
			}
			mimeType := img.MimeType
			if mimeType == "" {
				mimeType = "image/png"
			}
			blocks = append(blocks, map[string]any{
				"type":     "image",
				"mimeType": mimeType,
				"data":     img.DataBase64,
			})
		}
		if len(blocks) == 0 {
			blocks = append(blocks, map[string]any{"type": "text", "text": ""})
		}

		var onUpdate acp.UpdateSink
		if req.Progress != nil {
			onUpdate = req.Progress.HandleACPUpdate
		}

		res, err := mgr.RunPrompt(ctx, req.SessionID, cwd, blocks, settings, onUpdate)
		if err != nil {
			return channels.TurnResponse{}, err
		}
		sessID := res.SessionID
		if sessID == "" {
			sessID = req.SessionID
		}
		return channels.TurnResponse{
			SessionID:   sessID,
			Text:        strings.TrimSpace(res.Text),
			Attachments: outboundAttachments(res.Attachments),
		}, nil
	}
}

// outboundAttachments maps ACP turn attachments (files recorded via
// attach_file during the turn) to JMAP outbound attachments.
func outboundAttachments(atts []acp.TurnAttachment) []jmap.OutboundAttachment {
	if len(atts) == 0 {
		return nil
	}
	out := make([]jmap.OutboundAttachment, 0, len(atts))
	for _, att := range atts {
		if strings.TrimSpace(att.Path) == "" {
			continue
		}
		out = append(out, jmap.OutboundAttachment{
			Path:        att.Path,
			Filename:    att.Filename,
			ContentType: att.ContentType,
		})
	}
	if len(out) == 0 {
		return nil
	}
	return out
}

func buildChannelDeps() channels.CLIDeps {
	return channels.CLIDeps{
		BuildHandler: func(cfg channels.GatewayConfig) (channels.TurnHandler, error) {
			return newACPTurnHandler(cfg, resolveQuartzServeArgv(cfg), false), nil
		},
		BuildACPHandler: func(cfg channels.GatewayConfig) (channels.TurnHandler, error) {
			var argv []string
			if strings.TrimSpace(cfg.ACPAgent) != "" {
				argv = strings.Fields(cfg.ACPAgent)
			}
			return newACPTurnHandler(cfg, argv, true), nil
		},
	}
}
