// Copyright (c) 2026 Sora Shigotaku. MIT License.
#include "PioneerAutopilotModule.h"

#include "PAHttpServer.h"
#include "PARuntime.h"
#include "UObject/UObjectGlobals.h"

DEFINE_LOG_CATEGORY(LogPioneerAutopilot);

void FPioneerAutopilotModule::StartupModule()
{
	Runtime = NewObject<UPARuntime>(GetTransientPackage(), TEXT("PioneerAutopilotRuntime"));
	Runtime->AddToRoot();

	if (!IsRunningCommandlet())
	{
		HttpServer = MakeUnique<FPAHttpServer>(Runtime, 8090);
		HttpServer->Start();
		UE_LOG(LogPioneerAutopilot, Log, TEXT("Pioneer Autopilot started"));
	}
}

void FPioneerAutopilotModule::ShutdownModule()
{
	if (HttpServer.IsValid())
	{
		HttpServer->Stop();
		HttpServer.Reset();
	}
	if (Runtime)
	{
		// On engine exit the exit purge destroys every UObject (rooted ones included) and resets
		// its InternalIndex to INDEX_NONE before modules are shut down, so unrooting here would
		// hit the Index >= 0 assertion in FUObjectArray::IndexToObject. Only unroot while the
		// object is still registered (module unload during a live session).
		if (UObjectInitialized() && !IsEngineExitRequested() && Runtime->GetUniqueID() != static_cast<uint32>(INDEX_NONE))
		{
			Runtime->RemoveFromRoot();
		}
		Runtime = nullptr;
	}
}

IMPLEMENT_MODULE(FPioneerAutopilotModule, PioneerAutopilot)
