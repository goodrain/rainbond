// RAINBOND, Application Management Platform
// Copyright (C) 2014-2026 Goodrain Co., Ltd.

// This program is free software: you can redistribute it and/or modify
// it under the terms of the GNU General Public License as published by
// the Free Software Foundation, either version 3 of the License, or
// (at your option) any later version. For any non-GPL usage of Rainbond,
// one or multiple Commercial Licenses authorized by Goodrain Co., Ltd.
// must be obtained first.

// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
// GNU General Public License for more details.

// You should have received a copy of the GNU General Public License
// along with this program. If not, see <http://www.gnu.org/licenses/>.

package buildkit

// DaemonlessCommand preserves buildctl arguments as positional parameters while
// allowing official images to initialize the daemon's cgroup namespace. Older
// images without that entrypoint and an explicit BUILDKITD keep their behavior.
func DaemonlessCommand() []string {
	return []string{
		"/bin/sh", "-ec",
		`if [ "${BUILDKITD+x}" != x ] && command -v buildkitd-entrypoint >/dev/null 2>&1; then
    export BUILDKITD=buildkitd-entrypoint
fi
exec buildctl-daemonless.sh "$@"`,
		"rainbond-buildkit",
	}
}
