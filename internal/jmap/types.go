// Package jmap implements an RFC 8620 / RFC 8621 JMAP email transport adapter
// compatible with Quartz's Python JmapAdapter.
package jmap

import (
	"context"
	"net/http"
	"os"
	"path/filepath"
	"time"
)

const (
	CoreCapability       = "urn:ietf:params:jmap:core"
	MailCapability       = "urn:ietf:params:jmap:mail"
	SubmissionCapability = "urn:ietf:params:jmap:submission"

	DefaultMaxAttachmentBytes = 50 * 1024 * 1024
	DefaultMaxBodyValueBytes  = 1 * 1024 * 1024
	MaxCatchupPages           = 10

	maxChangesPages      = 10
	emailGetChunkSize    = 50
	maxReferencesLen     = 20
	maxRedirects         = 5
	maxResponseBodyBytes = 32 * 1024 * 1024
	maxThreadMetaCache   = 500
	maxRecentSentIDs     = 200
)

// DefaultPasswordFile returns ~/.quartz/channels/jmap.password.
func DefaultPasswordFile() string {
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		return filepath.Join(".quartz", "channels", "jmap.password")
	}
	return filepath.Join(home, ".quartz", "channels", "jmap.password")
}

// MessageHandler processes a normalized inbound message.
type MessageHandler func(ctx context.Context, msg InboundMessage) error

// InboundAttachment is metadata for a file attached to an inbound message.
type InboundAttachment struct {
	AttachmentID string `json:"attachment_id"`
	Filename     string `json:"filename"`
	ContentType  string `json:"content_type"`
	Size         *int64 `json:"size"`
}

// InboundMessage is the normalized inbound message delivered by channel adapters.
type InboundMessage struct {
	Channel         string              `json:"channel"`
	ThreadID        string              `json:"thread_id"`
	MessageID       string              `json:"message_id"`
	Sender          string              `json:"sender"`
	SenderName      *string             `json:"sender_name"`
	Subject         string              `json:"subject"`
	Text            string              `json:"text"`
	RawText         string              `json:"raw_text"`
	Timestamp       string              `json:"timestamp"`
	Labels          []string            `json:"labels"`
	Headers         map[string]string   `json:"headers"`
	Attachments     []InboundAttachment `json:"attachments"`
	IsAuthenticated bool                `json:"is_authenticated"`
	IsSpam          bool                `json:"is_spam"`
}

// OutboundAttachment is a local file to send alongside an outbound message/reply.
type OutboundAttachment struct {
	Path        string
	Filename    string
	ContentType string
}

// OutboundReply is a normalized outbound reply.
type OutboundReply struct {
	ThreadID    string
	InReplyTo   *string
	Text        string
	HTML        *string
	Attachments []OutboundAttachment
	Subject     *string
	Recipient   *string
}

// OutboundMessage is a normalized proactive outbound message starting a new thread.
type OutboundMessage struct {
	Recipient   string
	Subject     string
	Text        string
	HTML        *string
	Attachments []OutboundAttachment
}

// OutboundSent holds identifiers returned after sending a new outbound thread.
type OutboundSent struct {
	ThreadID  string  `json:"thread_id"`
	MessageID *string `json:"message_id"`
}

// Config configures a JMAP Client.
type Config struct {
	ServerURL                 string
	Username                  string
	Password                  string
	BearerToken               string
	Channel                   string
	SelfAddress               string
	MaxAttachmentBytes        int64
	MaxInboundAttachmentBytes int64
	ReconnectBase             time.Duration
	ReconnectMax              time.Duration
	SendRetryAttempts         int
	SendRetryBase             time.Duration
	SSEPingSeconds            int
	CatchupPageSize           int
	VerifyTLS                 bool
	InsecureSkipVerify        bool
	HTTPClient                *http.Client
}

// Session holds cached JMAP session discovery metadata.
type Session struct {
	AccountID       string            `json:"account_id"`
	APIURL          string            `json:"api_url"`
	UploadURL       string            `json:"upload_url"`
	DownloadURL     string            `json:"download_url"`
	EventSourceURL  string            `json:"event_source_url"`
	Capabilities    []string          `json:"capabilities"`
	MailboxesByRole map[string]string `json:"mailboxes_by_role"`
	JunkMailboxIDs  []string          `json:"junk_mailbox_ids"`
	IdentityID      *string           `json:"identity_id"`
	IdentityEmail   *string           `json:"identity_email"`
}

type threadMeta struct {
	messageIDs   []string
	references   []string
	subject      string
	replyAddress string
}
