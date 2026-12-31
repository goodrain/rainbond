package util

import (
	"fmt"
	"strings"
	"unicode"
)

// SplitShellWords splits a POSIX-style command line into argv tokens while
// preserving quoted segments, escaped characters, and backslash line
// continuations.
func SplitShellWords(input string) ([]string, error) {
	var (
		args      []string
		current   strings.Builder
		hasToken  bool
		inSingle  bool
		inDouble  bool
		escaped   bool
	)

	flush := func() {
		if hasToken {
			args = append(args, current.String())
			current.Reset()
			hasToken = false
		}
	}

	runes := []rune(input)
	for i := 0; i < len(runes); i++ {
		r := runes[i]

		if escaped {
			if r == '\r' && i+1 < len(runes) && runes[i+1] == '\n' {
				i++
				escaped = false
				continue
			}
			if r == '\n' {
				escaped = false
				continue
			}
			if inDouble && r != '"' && r != '\\' && r != '$' && r != '`' {
				current.WriteRune('\\')
			}
			current.WriteRune(r)
			hasToken = true
			escaped = false
			continue
		}

		if inSingle {
			if r == '\'' {
				inSingle = false
			} else {
				current.WriteRune(r)
				hasToken = true
			}
			continue
		}

		if inDouble {
			switch r {
			case '"':
				inDouble = false
			case '\\':
				escaped = true
			default:
				current.WriteRune(r)
				hasToken = true
			}
			continue
		}

		switch {
		case r == '\\':
			escaped = true
		case r == '\'':
			inSingle = true
			hasToken = true
		case r == '"':
			inDouble = true
			hasToken = true
		case unicode.IsSpace(r):
			flush()
		default:
			current.WriteRune(r)
			hasToken = true
		}
	}

	if escaped {
		current.WriteRune('\\')
		hasToken = true
	}
	if inSingle || inDouble {
		return nil, fmt.Errorf("unterminated quoted string")
	}

	flush()
	return args, nil
}
