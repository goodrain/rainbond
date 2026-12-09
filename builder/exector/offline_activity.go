package exector

import (
	"context"
	"os"
	"time"

	"github.com/goodrain/rainbond/config/configs"
	"github.com/goodrain/rainbond/mq/api/grpc/pb"
	"github.com/goodrain/rainbond/pkg/offlineupgrade"
	"github.com/google/uuid"
	"github.com/sirupsen/logrus"
)

func (e *exectorManager) registerOfflineActivity(task *pb.TaskMessage) (func(), error) {
	if e.KubeClient == nil || task.TaskType == "warmup" {
		return func() {}, nil
	}
	ctx := e.ctx
	if ctx == nil {
		ctx = context.Background()
	}
	pod := os.Getenv("POD_NAME")
	if pod == "" {
		pod, _ = os.Hostname()
	}
	namespace := os.Getenv("RBD_NAMESPACE")
	if namespace == "" {
		namespace = "rbd-system"
	}
	taskID := task.TaskId
	if taskID == "" {
		taskID = uuid.NewString()
	}
	return offlineupgrade.RegisterBuildActivity(ctx, e.KubeClient, namespace, pod, taskID)
}
func (e *exectorManager) finishOfflineActivity(task *pb.TaskMessage) {
	if value, ok := e.offlineActivities.LoadAndDelete(task); ok {
		value.(func())()
	}
}
func (e *exectorManager) returnOfflineTask(task *pb.TaskMessage) error {
	if e.mqClient == nil {
		if e.callback != nil {
			e.callback(task)
			return nil
		}
		return ErrCallback
	}
	ctx := e.ctx
	if ctx == nil {
		ctx = context.Background()
	}
	topic := configs.Default().ChaosConfig.Topic
	if topic == "" {
		topic = "builder"
	}
	for {
		attempt, cancel := context.WithTimeout(ctx, 10*time.Second)
		_, err := e.mqClient.Enqueue(attempt, &pb.EnqueueRequest{Topic: topic, Message: task})
		cancel()
		if err == nil {
			return nil
		}
		logrus.Warn("cannot return paused build to the durable queue; retrying before acknowledging quiescence")
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(time.Second):
		}
	}
}
