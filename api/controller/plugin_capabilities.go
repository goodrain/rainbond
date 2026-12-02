package controller

import (
	"net/http"

	"github.com/goodrain/rainbond/db"
	"github.com/goodrain/rainbond/pkg/recoveryguard"
	httputil "github.com/goodrain/rainbond/util/http"
)

// PluginCapabilitiesController exposes the platform admission bridge contract.
type PluginCapabilitiesController struct {
	capabilities func() recoveryguard.BridgeCapabilities
}

// GetCapabilities returns the generic admission capabilities without object data.
func (c *PluginCapabilitiesController) GetCapabilities(w http.ResponseWriter, r *http.Request) {
	build := c.capabilities
	if build == nil {
		build = func() recoveryguard.BridgeCapabilities {
			manager := db.GetManager()
			if manager == nil {
				return recoveryguard.PluginCapabilities(nil)
			}
			return recoveryguard.PluginCapabilities(manager.DB())
		}
	}
	httputil.ReturnSuccess(r, w, build())
}

// GetPluginCapabilitiesController creates the read-only capabilities controller.
func GetPluginCapabilitiesController() *PluginCapabilitiesController {
	return &PluginCapabilitiesController{}
}
