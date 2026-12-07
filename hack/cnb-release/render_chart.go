//go:build ignore

package main

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"sort"
	"strings"

	"helm.sh/helm/v3/pkg/chart/loader"
	"helm.sh/helm/v3/pkg/chartutil"
	"helm.sh/helm/v3/pkg/engine"
	utilyaml "k8s.io/apimachinery/pkg/util/yaml"
	"sigs.k8s.io/yaml"
)

func main() {
	inventory := len(os.Args) == 5 && os.Args[1] == "--inventory"
	if inventory {
		os.Args = append([]string{os.Args[0]}, os.Args[2:]...)
	}
	if len(os.Args) != 4 {
		panic("usage: render-check CHART CNB_DESCRIPTOR_RELEASE OUTPUT")
	}
	chart, err := loader.Load(os.Args[1])
	if err != nil {
		panic(err)
	}
	values := map[string]interface{}{"architecture": "replication", "global": map[string]interface{}{"security": map[string]interface{}{"allowInsecureImages": true}}, "nfs": map[string]interface{}{"server": "192.0.2.10", "path": "/offline-render"}, "Cluster": map[string]interface{}{"installVersion": os.Args[2], "gatewayIngressIPs": "192.0.2.10", "nodesForGateway": []interface{}{map[string]interface{}{"name": "test-node", "internalIP": "192.0.2.10", "externalIP": "192.0.2.10"}}, "nodesForChaos": []interface{}{map[string]interface{}{"name": "test-node"}}}}
	renderedValues, err := chartutil.ToRenderValues(chart, values, chartutil.ReleaseOptions{Name: "rainbond-test", Namespace: "rbd-system", IsInstall: true}, chartutil.DefaultCapabilities)
	if err != nil {
		panic(err)
	}
	files, err := engine.Render(chart, renderedValues)
	if err != nil {
		panic(err)
	}
	if inventory {
		seen := map[string]bool{}
		var walk func(interface{})
		walk = func(raw interface{}) {
			switch value := raw.(type) {
			case map[string]interface{}:
				for key, item := range value {
					if key == "image" {
						if image, ok := item.(string); ok && image != "" {
							seen[image] = true
						}
					}
					walk(item)
				}
			case []interface{}:
				for _, item := range value {
					walk(item)
				}
			}
		}
		for name, text := range files {
			if !strings.HasSuffix(name, ".yaml") {
				continue
			}
			decoder := utilyaml.NewYAMLOrJSONDecoder(strings.NewReader(text), 4096)
			for {
				var object map[string]interface{}
				err := decoder.Decode(&object)
				if err == io.EOF {
					break
				}
				if err != nil {
					panic(err)
				}
				walk(object)
			}
		}
		var images []string
		for image := range seen {
			images = append(images, image)
		}
		sort.Strings(images)
		if len(images) == 0 {
			panic("actual fixed chart rendered no images")
		}
		rendered, _ := json.Marshal(files)
		checksum := sha256.Sum256(rendered)
		data, err := json.MarshalIndent(map[string]interface{}{"schema_version": 1, "kind": "actual-helm-image-inventory", "actual_helm_sdk_render": true, "rendered_manifests_sha256": hex.EncodeToString(checksum[:]), "images": images}, "", "  ")
		if err != nil {
			panic(err)
		}
		if err = os.WriteFile(os.Args[3], data, 0600); err != nil {
			panic(err)
		}
		return
	}
	var images []string
	count := 0
	for name, text := range files {
		if !strings.HasSuffix(name, ".yaml") {
			continue
		}
		var object map[string]interface{}
		if err := yaml.Unmarshal([]byte(text), &object); err != nil {
			panic(err)
		}
		rows := []interface{}{object}
		if object["kind"] == "List" {
			rows, _ = object["items"].([]interface{})
		}
		for _, raw := range rows {
			obj, ok := raw.(map[string]interface{})
			if !ok {
				continue
			}
			spec, _ := obj["spec"].(map[string]interface{})
			if obj["kind"] == "RbdComponent" {
				image, _ := spec["image"].(string)
				if image == "" || spec["imagePullPolicy"] != "Never" {
					panic("component must use a fixed cached test image and Never policy")
				}
				images = append(images, image)
				count++
			}
			if obj["kind"] == "Deployment" {
				template := spec["template"].(map[string]interface{})
				pod := template["spec"].(map[string]interface{})
				containers := pod["containers"].([]interface{})
				for _, c := range containers {
					container := c.(map[string]interface{})
					image, _ := container["image"].(string)
					if image == "" || container["imagePullPolicy"] != "Never" {
						panic("operator must use fixed cached image and Never policy")
					}
					images = append(images, image)
					count++
				}
			}
		}
	}
	if count < 12 {
		panic("rendered chart is missing platform executors")
	}
	data, err := json.MarshalIndent(map[string]interface{}{"actual_helm_sdk_render": true, "executors": count, "all_image_pull_policy_never": true, "images": images}, "", "  ")
	if err != nil {
		panic(err)
	}
	if err = os.WriteFile(os.Args[3], data, 0644); err != nil {
		panic(err)
	}
	fmt.Println("实际 Helm 渲染检查通过")
}
