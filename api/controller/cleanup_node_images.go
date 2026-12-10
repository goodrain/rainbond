package controller

import (
	"context"

	guard "github.com/goodrain/rainbond/pkg/cleanup"
)

func (h *CleanupCoordinationHandler) validateNodeImageReferences(ctx context.Context, request guard.CoordinationRequest, intent guard.NodeJobIntent) error {
	if intent.ResourceType != "images" {
		return nil
	}
	metadata, err := guard.DecodeNodeImageMetadata(intent.ImageMetadata, intent.Entry, intent.Fingerprint)
	if err != nil {
		return err
	}
	refs, err := guard.ReadRegionReferenceInventory(h.database(), request.StorageID, request.Generation)
	if err != nil {
		return err
	}
	if h.clusterReferences == nil {
		return guard.ErrCoordinationUnavailable
	}
	live, err := h.clusterReferences(ctx)
	if err != nil {
		return err
	}
	refs = guard.MergeReferenceInventories(refs, live)
	referenced, err := guard.NodeImageReferenced(metadata, refs)
	if err != nil {
		return err
	}
	if referenced {
		return guard.ErrCoordinationBusy
	}
	return nil
}
