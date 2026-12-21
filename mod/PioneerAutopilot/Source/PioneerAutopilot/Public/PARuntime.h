// Copyright (c) 2026 Sora Shigotaku. MIT License.
#pragma once

#include "CoreMinimal.h"
#include "UObject/Object.h"
#include "PARuntime.generated.h"

class APAAutopilotController;
class UWorld;

DECLARE_LOG_CATEGORY_EXTERN(LogPioneerAutopilot, Log, All);

/** A command typed by the player, either "/ai <text>" in chat or a CLI command relayed by the agent. */
struct FPACommand
{
	int32 Id = 0;
	FString Sender;
	FString Text;
	double GameTime = 0.0;
};

/** Live collection target displayed in the clickable Slate HUD overlay and synced with the Python agent. */
struct FPACollectionTarget
{
	FString Resource = TEXT("Iron Ore");
	int32 Collected = 0;
	int32 Target = 200;
	bool bUserOverride = false;
	int32 Revision = 0;
};

/**
 * Process-wide autopilot state. All access happens on the game thread:
 * HTTP handlers are marshalled there by FPAHttpServer before touching this object.
 */
UCLASS()
class UPARuntime : public UObject
{
	GENERATED_BODY()

public:
	bool bAutopilotPaused = false;
	bool bAutoPauseOnManualInput = true;
	bool bOpportunisticPickup = true;
	FString PauseReason;

	/** Shared collection target read by both the clickable HUD overlay and the Python planner/mining loop. */
	FPACollectionTarget CollectionTarget;

	/** Apply a live edit from the on-screen Slate HUD overlay. */
	void SetCollectionTargetFromHUD(int32 NewTarget);

	/** Queue a player command (from chat or the SML /ai command). */
	void QueueCommand(const FString& Sender, const FString& Text);

	/** Commands not yet delivered to the agent. Delivered commands are removed. */
	TArray<FPACommand> DrainCommands();

	/** Commands not yet delivered to the agent, left in the queue (GET /api/state?peek=1). */
	TArray<FPACommand> PeekCommands() const { return PendingCommands; }

	int32 NumPendingCommands() const { return PendingCommands.Num(); }

	/** Record a chat line seen by the chat poller; returns true if it was an /ai command. */
	bool HandleChatLine(const FString& Sender, const FString& Text);

	/** Find the controller for this world, spawning it if needed. */
	APAAutopilotController* GetController(UWorld* World);

	void SetPaused(bool bPaused, const FString& Reason);

private:
	TArray<FPACommand> PendingCommands;
	int32 NextCommandId = 1;
	TWeakObjectPtr<APAAutopilotController> Controller;
};
