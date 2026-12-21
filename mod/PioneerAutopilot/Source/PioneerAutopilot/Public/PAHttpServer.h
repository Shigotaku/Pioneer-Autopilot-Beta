// Copyright (c) 2026 Sora Shigotaku. MIT License.
#pragma once

#include "CoreMinimal.h"
#include "HttpRouteHandle.h"

class IHttpRouter;
class UPARuntime;

/**
 * Local HTTP JSON server on 127.0.0.1:8090.
 * Route handlers may run off the game thread, so every handler that touches the world
 * is marshalled onto the game thread with AsyncTask and completes the request from there.
 */
class FPAHttpServer
{
public:
	FPAHttpServer(UPARuntime* InRuntime, uint32 InPort);
	~FPAHttpServer();

	void Start();
	void Stop();

private:
	TWeakObjectPtr<UPARuntime> Runtime;
	uint32 Port;
	TSharedPtr<IHttpRouter> Router;
	TArray<FHttpRouteHandle> RouteHandles;

	void RegisterRoutes();
};
