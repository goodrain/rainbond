package sources

import (
	"testing"

	containerdevents "github.com/containerd/containerd/api/events"
	"github.com/containerd/typeurl/v2"
	gogotypes "github.com/gogo/protobuf/types"
	"google.golang.org/protobuf/types/known/anypb"
)

func TestContainerdTaskEventAnyCompatibility(t *testing.T) {
	wire, err := anypb.New(&containerdevents.TaskStart{ContainerID: "compat-container", Pid: 42})
	if err != nil {
		t.Fatal(err)
	}
	tests := map[string]typeurl.Any{
		"protobuf Any": wire,
		"gogo Any":     &gogotypes.Any{TypeUrl: wire.TypeUrl, Value: wire.Value},
	}
	for name, envelope := range tests {
		t.Run(name, func(t *testing.T) {
			decoded, err := typeurl.UnmarshalAny(envelope)
			if err != nil {
				t.Fatal(err)
			}
			event, ok := decoded.(*containerdevents.TaskStart)
			if !ok || event.ContainerID != "compat-container" || event.Pid != 42 {
				t.Fatalf("decoded task event = %#v", decoded)
			}
		})
	}
}
