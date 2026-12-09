package offlineupgrade

import (
	"fmt"

	"golang.org/x/sys/unix"
)

const freeSpaceReserve uint64 = 512 << 20

func freeBytes(path string) (uint64, error) {
	var stat unix.Statfs_t
	if err := unix.Statfs(path, &stat); err != nil {
		return 0, err
	}
	return uint64(stat.Bavail) * uint64(stat.Bsize), nil
}
func (s *Service) checkSpace(required uint64) error {
	available, err := freeBytes(s.Config.Root)
	if err != nil {
		return err
	}
	if available < required+freeSpaceReserve {
		return fmt.Errorf("%w: insufficient space for the archive and its verified contents", ErrUnavailable)
	}
	return nil
}
