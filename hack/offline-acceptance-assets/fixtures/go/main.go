package main

import (
	"fmt"
	"net/http"
	"os"

	"offline.fixture/marker"
)

func main() {
	if port := os.Getenv("PORT"); port != "" {
		http.HandleFunc("/", func(w http.ResponseWriter, _ *http.Request) {
			fmt.Fprint(w, marker.Value)
		})
		if err := http.ListenAndServe(":"+port, nil); err != nil {
			panic(err)
		}
		return
	}
	fmt.Println(marker.Value)
}
