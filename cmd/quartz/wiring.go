package main

import (
	"context"
	"fmt"
	"os"
	"strings"

	"github.com/danielwijaya93/quartz/internal/acp"
	"github.com/danielwijaya93/quartz/internal/channels"
)

func buildChannelDeps() channels.CLIDeps {
	return channels.CLIDeps{
		BuildHandler: func(_ channels.GatewayConfig) (channels.TurnHandler, error) {
			return nil, fmt.Errorf("quartz-go only runs --acp-direct email relays; use the Python 'quartz' CLI for the Quartz coding agent email channel")
		},
		BuildACPHandler: func(cfg channels.GatewayConfig) (channels.TurnHandler, error) {
			cwd := cfg.Cwd
			if cwd == "" {
				cwd, _ = os.Getwd()
			}
			acpCfg := acp.LoadConfig("")
			var opts []acp.ManagerOption
			if strings.TrimSpace(cfg.ACPAgent) != "" {
				opts = append(opts, acp.WithCommandArgv(strings.Fields(cfg.ACPAgent)))
			}
			mgr := acp.NewManager(cwd, &acpCfg, opts...)

			var settings *acp.SessionSettings
			if acpCfg.Mode != "" {
				settings = &acp.SessionSettings{Mode: acpCfg.Mode}
			}

			return func(ctx context.Context, req channels.TurnRequest) (channels.TurnResponse, error) {
				blocks := make([]map[string]any, 0, 1+len(req.Images))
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
					SessionID: sessID,
					Text:      strings.TrimSpace(res.Text),
				}, nil
			}, nil
		},
	}
}
