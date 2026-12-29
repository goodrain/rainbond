//go:build windows

package upgradepreflight

import "errors"

func availableDiskBytes(_ string) (uint64, error) {
	return 0, errors.New("disk free-space probe unsupported on windows")
}
