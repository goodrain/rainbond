package store

import (
	"sync"
	"testing"

	corev1 "k8s.io/api/core/v1"
)

// capability_id: rainbond.worker.pod-listener-handoff
func TestPodListenerHandoff(t *testing.T) {
	s := &appRuntimeStore{podUpdateListeners: make(map[string]chan<- *corev1.Pod)}
	oldQueue, newQueue := make(chan *corev1.Pod, 1), make(chan *corev1.Pod, 1)
	oldPod, newPod := &corev1.Pod{}, &corev1.Pod{}
	s.RegistPodUpdateListener("podEvent", oldQueue)
	s.notifyPodUpdateListeners(oldPod)
	// A full old queue must not block unregistration.
	s.notifyPodUpdateListeners(oldPod)
	s.UnRegistPodUpdateListener("podEvent")
	s.RegistPodUpdateListener("podEvent", newQueue)
	s.notifyPodUpdateListeners(newPod)
	if <-oldQueue != oldPod {
		t.Fatal("old queue changed")
	}
	if <-newQueue != newPod {
		t.Fatal("new update was lost or replaced by a stale update")
	}
	s.UnRegistPodUpdateListener("podEvent")
	s.notifyPodUpdateListeners(newPod)
	if len(oldQueue) != 0 || len(newQueue) != 0 {
		t.Fatal("unregistered listener received an update")
	}

	// Exercise informer delivery racing with leader subscription changes.
	var wg sync.WaitGroup
	wg.Add(1)
	go func() {
		defer wg.Done()
		for i := 0; i < 1000; i++ {
			s.notifyPodUpdateListeners(newPod)
		}
	}()
	for i := 0; i < 100; i++ {
		s.RegistPodUpdateListener("podEvent", make(chan *corev1.Pod, 1))
		s.UnRegistPodUpdateListener("podEvent")
	}
	wg.Wait()
}
