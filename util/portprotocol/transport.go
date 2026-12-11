// Package portprotocol maps Rainbond application protocols to Kubernetes transports.
package portprotocol

import (
	"strings"

	corev1 "k8s.io/api/core/v1"
)

// Normalize converts supported concrete port protocols (and the legacy
// "stream" alias) into canonical lowercase values. Unknown or empty values
// return ("", false).
func Normalize(protocol string) (string, bool) {
	switch strings.ToLower(strings.TrimSpace(protocol)) {
	case "stream":
		return "tcp", true
	case "http", "https", "tcp", "udp", "tcp+udp", "grpc", "mysql", "sctp":
		return strings.ToLower(strings.TrimSpace(protocol)), true
	default:
		return "", false
	}
}

// Transports expands a component protocol without treating a combined mode as a wire protocol.
func Transports(protocol string) []corev1.Protocol {
	switch strings.ToLower(strings.TrimSpace(protocol)) {
	case "", "http", "https", "grpc", "mysql", "tcp", "stream":
		// "stream" is retained as a legacy alias for TCP so existing database
		// records and historical snapshots do not silently drop Service ports.
		return []corev1.Protocol{corev1.ProtocolTCP}
	case "udp":
		return []corev1.Protocol{corev1.ProtocolUDP}
	case "tcp+udp":
		return []corev1.Protocol{corev1.ProtocolTCP, corev1.ProtocolUDP}
	case "sctp":
		return []corev1.Protocol{corev1.ProtocolSCTP}
	default:
		return nil
	}
}

// Allows reports whether every requested transport is supported by the component.
func Allows(component, route string) bool {
	available, requested := Transports(component), Transports(route)
	if len(requested) == 0 {
		return false
	}
	for _, want := range requested {
		found := false
		for _, have := range available {
			if have == want {
				found = true
				break
			}
		}
		if !found {
			return false
		}
	}
	return true
}

// Canonical returns the normalized transport mode represented by Kubernetes ports.
func Canonical(protocols []corev1.Protocol) string {
	tcp, udp := false, false
	for _, p := range protocols {
		if p == corev1.ProtocolUDP {
			udp = true
		} else if p == corev1.ProtocolTCP || p == "" {
			tcp = true
		}
	}
	if tcp && udp {
		return "tcp+udp"
	}
	if udp {
		return "udp"
	}
	return "tcp"
}
