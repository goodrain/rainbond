package model

import "k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"

// UpdateAbilityReq -
type UpdateAbilityReq struct {
	//AbilityID string                    `json:"ability_id" validate:"required"`
	Object *unstructured.Unstructured `json:"object" validate:"required"`
}

// AbilityResp -
type AbilityResp struct {
	Name       string `json:"name"`
	APIVersion string `json:"api_version"`
	Kind       string `json:"kind"`
	AbilityID  string `json:"ability_id"`
}

// ComponentStatus holds the status information of a component
type ComponentStatus struct {
	Name               string            `json:"name"`
	Status             string            `json:"status"` // Completed, Upgrading, Failed
	Progress           int64             `json:"progress"`
	Message            string            `json:"message"`
	TargetImage        string            `json:"target_image"`
	CurrentImage       string            `json:"current_image,omitempty"`
	Generation         int64             `json:"generation"`
	ObservedGeneration int64             `json:"observed_generation"`
	PodImages          []UpgradePodImage `json:"pod_images"`
}

// UpgradePodImage records the image and runtime evidence used to verify a rollout.
type UpgradePodImage struct {
	PodName       string `json:"pod_name"`
	ContainerName string `json:"container_name"`
	Image         string `json:"image"`
	RuntimeImage  string `json:"runtime_image"`
	ImageID       string `json:"image_id"`
	Ready         bool   `json:"ready"`
}
