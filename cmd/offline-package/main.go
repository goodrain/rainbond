// offline-package builds signed, self-contained update archives from prepared
// release assets. It does not fetch dependencies or generate signing keys.
package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"os"

	"github.com/goodrain/rainbond/pkg/offlinebundle"
	"github.com/goodrain/rainbond/pkg/offlinepackager"
)

func main() {
	source := flag.String("source", "", "Directory containing prepared payload files")
	manifestFile := flag.String("manifest", "", "Bundle manifest configuration JSON")
	keyFile := flag.String("key", "", "Owner-only Ed25519 publisher private key file, outside source")
	output := flag.String("output", "", "New output .tar path, outside source")
	flag.Parse()
	if *source == "" || *manifestFile == "" || *keyFile == "" || *output == "" {
		flag.Usage()
		os.Exit(2)
	}
	if !offlinepackager.OutsideSource(*source, *keyFile) {
		fail("publisher key must be outside the payload source")
	}
	file, err := os.Open(*manifestFile)
	if err != nil {
		fail("cannot read bundle configuration")
	}
	defer file.Close()
	decoder := json.NewDecoder(io.LimitReader(file, (1<<20)+1))
	decoder.DisallowUnknownFields()
	var manifest offlinebundle.Manifest
	if err := decoder.Decode(&manifest); err != nil {
		fail("invalid bundle configuration")
	}
	if err := decoder.Decode(new(interface{})); err != io.EOF {
		fail("bundle configuration must contain one JSON document")
	}
	key, err := offlinepackager.LoadPrivateKey(*keyFile)
	if err != nil {
		fail(err.Error())
	}
	defer clear(key)
	result, err := offlinepackager.Build(context.Background(), *source, manifest, key, *output)
	if err != nil {
		fail(err.Error())
	}
	if err := json.NewEncoder(os.Stdout).Encode(result); err != nil {
		fail("cannot write archive result")
	}
}

func fail(message string) { fmt.Fprintln(os.Stderr, message); os.Exit(1) }
