This directory is an explicit local replacement of github.com/goodrain/rainbond-oam at commit 3b1f45c9b5d684aee52c8fdf86ce36ae2c22823e.

Two upstream source files have minimal compatibility changes. pkg/util/docker/image.go uses github.com/distribution/reference and replaces removed SplitHostname calls with equivalent Domain/Path calls. pkg/util/image/containerd_client.go omits DefaultTLS only for explicitly selected HTTP so containerd 1.7 preserves the existing HTTP fallback; HTTPS TLS and credential configuration remain as upstream. No functions are removed.

Neither the official Go module archive nor the official GitHub source archive contains a standalone LICENSE or COPYING file. All original per-file copyright and license notices are preserved verbatim. UPSTREAM_PROVENANCE.json records the verified module checksum, both archive SHA-256 values, original file hashes, and the exact modified files.
