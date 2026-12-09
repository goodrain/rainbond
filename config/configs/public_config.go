package configs

import (
	"github.com/goodrain/rainbond-operator/util/constants"
	utils "github.com/goodrain/rainbond/util"
	"github.com/spf13/pflag"
)

// PublicConfig contains settings shared by Rainbond server components.
type PublicConfig struct {
	RbdNamespace  string
	GrdataPVCName string
	HostIP        string
}

// RbdNamespace returns the resolved server namespace. Commands that run before
// public flags are initialized retain their own environment or standard default.
func RbdNamespace() string {
	if config := Default(); config != nil && config.PublicConfig != nil && config.PublicConfig.RbdNamespace != "" {
		return config.PublicConfig.RbdNamespace
	}
	return utils.GetenvDefault("RBD_NAMESPACE", constants.Namespace)
}

// AddPublicFlags registers shared server flags and their environment defaults.
func AddPublicFlags(fs *pflag.FlagSet, pc *PublicConfig) {
	fs.StringVar(&pc.RbdNamespace, "rbd-namespace", utils.GetenvDefault("RBD_NAMESPACE", constants.Namespace), "rbd component namespace")
	fs.StringVar(&pc.GrdataPVCName, "grdata-pvc-name", "rbd-cpt-grdata", "The name of grdata persistent volume claim")
	fs.StringVar(&pc.HostIP, "hostIP", "", "Current node Intranet IP")
}
