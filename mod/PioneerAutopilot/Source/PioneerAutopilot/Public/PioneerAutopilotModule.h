// Copyright (c) 2026 Sora Shigotaku. MIT License.
#pragma once

#include "CoreMinimal.h"
#include "Modules/ModuleManager.h"

class FPAHttpServer;
class UPARuntime;

class FPioneerAutopilotModule : public IModuleInterface
{
public:
	virtual void StartupModule() override;
	virtual void ShutdownModule() override;

	static FPioneerAutopilotModule& Get()
	{
		return FModuleManager::LoadModuleChecked<FPioneerAutopilotModule>(TEXT("PioneerAutopilot"));
	}

	/** Runtime state shared by the HTTP server, chat command and controller. Game thread only. */
	UPARuntime* GetRuntime() const { return Runtime; }

private:
	TUniquePtr<FPAHttpServer> HttpServer;
	UPARuntime* Runtime = nullptr;
};
