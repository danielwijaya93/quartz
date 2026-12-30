package sudo

import (
	"strings"
	"testing"
)

func TestStaticSystemdTemplatesUsePlaceholderAndQuartzGo(t *testing.T) {
	if !strings.Contains(BrokerSocketUnit, "SocketGroup=<user>") {
		t.Fatalf("expected BrokerSocketUnit to contain SocketGroup=<user>, got:\n%s", BrokerSocketUnit)
	}
	if !strings.Contains(BrokerReqSocketUnit, "SocketGroup=<user>") {
		t.Fatalf("expected BrokerReqSocketUnit to contain SocketGroup=<user>, got:\n%s", BrokerReqSocketUnit)
	}
	if !strings.Contains(BrokerServiceUnit, "ExecStart=/usr/local/bin/quartz-go sudo broker") {
		t.Fatalf("expected BrokerServiceUnit to invoke /usr/local/bin/quartz-go, got:\n%s", BrokerServiceUnit)
	}
	if !strings.Contains(WebServiceUnit, "ExecStart=/usr/local/bin/quartz-go sudo web") {
		t.Fatalf("expected WebServiceUnit to invoke /usr/local/bin/quartz-go, got:\n%s", WebServiceUnit)
	}
}

func TestRenderSystemdUnitsParameterized(t *testing.T) {
	reqUnit := RenderBrokerReqSocketUnit(SystemdUnitOptions{SocketGroup: "alice"})
	if !strings.Contains(reqUnit, "SocketGroup=alice") {
		t.Fatalf("expected SocketGroup=alice in:\n%s", reqUnit)
	}

	sockUnit := RenderBrokerSocketUnit(SystemdUnitOptions{SocketGroup: "alice", WebGroup: "webgrp"})
	if !strings.Contains(sockUnit, "SocketGroup=alice") || !strings.Contains(sockUnit, "SocketGroup=webgrp") {
		t.Fatalf("expected parameterized socket groups in:\n%s", sockUnit)
	}

	brokerSvc := RenderBrokerServiceUnit(SystemdUnitOptions{})
	if !strings.Contains(brokerSvc, "ExecStart=/usr/local/bin/quartz-go sudo broker") {
		t.Fatalf("expected default /usr/local/bin/quartz-go in:\n%s", brokerSvc)
	}

	webSvc := RenderWebServiceUnit(SystemdUnitOptions{BinaryPath: "/opt/bin/quartz-go"})
	if !strings.Contains(webSvc, "ExecStart=/opt/bin/quartz-go sudo web") {
		t.Fatalf("expected custom binary path in:\n%s", webSvc)
	}

	// Default SocketGroup should never be empty.
	defaultUnit := RenderBrokerReqSocketUnit(SystemdUnitOptions{})
	if !strings.Contains(defaultUnit, "SocketGroup="+DefaultSocketGroup()) {
		t.Fatalf("expected default SocketGroup=%s in:\n%s", DefaultSocketGroup(), defaultUnit)
	}
}
