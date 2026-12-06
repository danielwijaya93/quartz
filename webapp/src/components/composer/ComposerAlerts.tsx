import * as React from "react";
import { Alert, Button } from "@heroui/react";
import { X } from "lucide-react";

export function ComposerAlerts({
  fatalError,
  payloadError,
  voiceError = null,
  onDismissPayloadError,
  onDismissVoiceError,
}: {
  fatalError: string | null;
  payloadError: string | null;
  voiceError?: string | null;
  onDismissPayloadError?: () => void;
  onDismissVoiceError?: () => void;
}): React.ReactElement | null {
  if (fatalError !== null) {
    return (
      <Alert status="danger" role="alert">
        <Alert.Indicator />
        <Alert.Content>
          <Alert.Title>Input is blocked</Alert.Title>
          <Alert.Description>
            <span className="text-sm">{fatalError} — start a new session to continue.</span>
          </Alert.Description>
        </Alert.Content>
      </Alert>
    );
  }
  if (payloadError !== null) {
    return (
      <Alert status="danger" role="alert">
        <Alert.Indicator />
        <Alert.Content>
          <Alert.Title>Message too large</Alert.Title>
          <Alert.Description>
            <span className="text-sm">{payloadError}</span>
          </Alert.Description>
        </Alert.Content>
        {onDismissPayloadError ? (
          <Button
            size="sm"
            variant="ghost"
            isIconOnly
            onPress={onDismissPayloadError}
            aria-label="Dismiss error"
            className="size-7 shrink-0 rounded-full text-muted hover:text-foreground"
          >
            <X aria-hidden="true" className="size-3.5" />
          </Button>
        ) : null}
      </Alert>
    );
  }
  if (voiceError !== null) {
    return (
      <Alert status="danger" role="alert">
        <Alert.Indicator />
        <Alert.Content>
          <Alert.Title>Voice input</Alert.Title>
          <Alert.Description>
            <span className="text-sm">{voiceError}</span>
          </Alert.Description>
        </Alert.Content>
        {onDismissVoiceError ? (
          <Button
            size="sm"
            variant="ghost"
            isIconOnly
            onPress={onDismissVoiceError}
            aria-label="Dismiss voice error"
            className="size-7 shrink-0 rounded-full text-muted hover:text-foreground"
          >
            <X aria-hidden="true" className="size-3.5" />
          </Button>
        ) : null}
      </Alert>
    );
  }
  return null;
}
