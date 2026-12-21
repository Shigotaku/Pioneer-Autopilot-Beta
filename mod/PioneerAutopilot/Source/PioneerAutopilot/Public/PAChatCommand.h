// Copyright (c) 2026 Sora Shigotaku. MIT License.
#pragma once

#include "CoreMinimal.h"
#include "Command/ChatCommandInstance.h"
#include "PAChatCommand.generated.h"

/**
 * SML chat command "/ai ...". SML intercepts slash commands before they reach the chat log,
 * so this is the primary path for in-game commands; the chat poller in APAAutopilotController
 * is a fallback for builds where slash commands are echoed to chat.
 */
UCLASS()
class APAChatCommand : public AChatCommandInstance
{
	GENERATED_BODY()

public:
	APAChatCommand();

	virtual EExecutionStatus ExecuteCommand_Implementation(UCommandSender* Sender, const TArray<FString>& Arguments, const FString& Label) override;
};
