package cnbprepare

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"regexp"
	"strings"
)

// CapabilityLabel contains the producer-generated runtime inventory.
const CapabilityLabel = "io.rainbond.cnb.capabilities"

// Version describes an actual runtime choice for one image architecture.
type Version struct {
	Version string `json:"version"`
	Default bool   `json:"default"`
}

var snapshotPattern = regexp.MustCompile(`^[0-9a-f]{16}$`)
var numericPrefix = regexp.MustCompile(`^[0-9]+(?:\.[0-9]+)*`)
var numericVersion = regexp.MustCompile(`^[0-9]+(?:\.[0-9]+)*(?:[+_\-][0-9A-Za-z.+_\-]+)?$`)

type capabilityDocument struct {
	SchemaVersion int
	Snapshot      string
	Architecture  string
	Languages     map[string][]Version
}

// ReadCapabilities reads the language portion of the tested producer schemas
// (schema_version 1, 2, or 3). Provenance and Run pairing remain producer
// concerns; runtime never selects a Run image from this label. PHP may share
// the Noble Builder with other runtimes.
func ReadCapabilities(raw, architecture string) (map[string][]Version, error) {
	doc, err := readCapabilities(raw, architecture)
	if err != nil {
		return nil, err
	}
	return doc.Languages, nil
}

func readCapabilities(raw, architecture string) (*capabilityDocument, error) {
	if len(raw) == 0 {
		return nil, errors.New("missing io.rainbond.cnb.capabilities label")
	}
	if len(raw) > 64*1024 {
		return nil, errors.New("CNB capabilities label exceeds 64 KiB")
	}
	decoder := json.NewDecoder(strings.NewReader(raw))
	if err := uniqueJSON(decoder, 0); err != nil {
		return nil, errors.New("invalid CNB capabilities JSON")
	}
	if _, err := decoder.Token(); err != io.EOF {
		return nil, errors.New("invalid trailing CNB capabilities JSON")
	}
	var label struct {
		SchemaVersion int    `json:"schema_version"`
		Snapshot      string `json:"snapshot"`
		Architecture  string `json:"architecture"`
		Languages     map[string][]struct {
			Version string `json:"version"`
			Default *bool  `json:"default"`
		} `json:"languages"`
	}
	if err := json.Unmarshal([]byte(raw), &label); err != nil {
		return nil, errors.New("invalid CNB capabilities fields")
	}
	if label.SchemaVersion != 1 && label.SchemaVersion != 2 && label.SchemaVersion != 3 {
		return nil, errors.New("unsupported CNB capabilities schema")
	}
	if label.SchemaVersion == 3 && !snapshotPattern.MatchString(label.Snapshot) {
		return nil, errors.New("invalid CNB capability snapshot")
	}
	if (architecture != "amd64" && architecture != "arm64") || label.Architecture != architecture {
		return nil, errors.New("CNB capability architecture differs from image config")
	}
	if len(label.Languages) == 0 || len(label.Languages) > 6 {
		return nil, errors.New("CNB capability languages are empty or invalid")
	}
	result := map[string][]Version{}
	for lang, entries := range label.Languages {
		switch lang {
		case "java", "nodejs", "python", "golang", "dotnet", "php":
		default:
			return nil, errors.New("unsupported CNB capability language")
		}
		if len(entries) == 0 || len(entries) > 2048 {
			return nil, fmt.Errorf("invalid %s capability versions", lang)
		}
		seen := map[string]bool{}
		defaults := 0
		for _, entry := range entries {
			version := entry.Version
			if len(version) > 128 || !numericVersion.MatchString(version) || seen[version] || entry.Default == nil {
				return nil, fmt.Errorf("invalid %s capability version or default", lang)
			}
			numeric := numericPrefix.FindString(version)
			parts := strings.Split(numeric, ".")
			if lang == "java" && (len(parts) != 1 || numeric != version) {
				return nil, errors.New("Java capability must use normalized major versions")
			}
			if lang != "java" && lang != "nodejs" && (len(parts) != 2 || numeric != version) {
				return nil, errors.New("CNB capability must use normalized major.minor versions")
			}
			seen[version] = true
			if *entry.Default {
				defaults++
			}
			result[lang] = append(result[lang], Version{Version: version, Default: *entry.Default})
		}
		if defaults != 1 {
			return nil, fmt.Errorf("%s capability requires exactly one default", lang)
		}
	}
	return &capabilityDocument{
		SchemaVersion: label.SchemaVersion,
		Snapshot:      label.Snapshot,
		Architecture:  label.Architecture,
		Languages:     result,
	}, nil
}

// uniqueJSON rejects duplicate object keys at every level before typed decoding.
func uniqueJSON(decoder *json.Decoder, depth int) error {
	if depth > 16 {
		return errors.New("JSON nesting limit exceeded")
	}
	token, err := decoder.Token()
	if err != nil {
		return err
	}
	delimiter, ok := token.(json.Delim)
	if !ok {
		return nil
	}
	switch delimiter {
	case '{':
		seen := map[string]bool{}
		for decoder.More() {
			key, err := decoder.Token()
			if err != nil {
				return err
			}
			name, ok := key.(string)
			if !ok || seen[name] {
				return errors.New("duplicate JSON key")
			}
			seen[name] = true
			if err = uniqueJSON(decoder, depth+1); err != nil {
				return err
			}
		}
		end, err := decoder.Token()
		if err != nil || end != json.Delim('}') {
			return errors.New("invalid object")
		}
	case '[':
		for decoder.More() {
			if err = uniqueJSON(decoder, depth+1); err != nil {
				return err
			}
		}
		end, err := decoder.Token()
		if err != nil || end != json.Delim(']') {
			return errors.New("invalid array")
		}
	default:
		return errors.New("invalid JSON delimiter")
	}
	return nil
}
