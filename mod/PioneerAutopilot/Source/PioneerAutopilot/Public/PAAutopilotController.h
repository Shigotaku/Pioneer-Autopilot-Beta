// Copyright (c) 2026 Sora Shigotaku. MIT License.
#pragma once

#include "CoreMinimal.h"
#include "GameFramework/Actor.h"
#include "InputCoreTypes.h"
#include "PAAutopilotController.generated.h"

class AFGCharacterPlayer;
class AFGResourceNode;
class SPACollectionOverlay;
class SWidget;
class UPARuntime;

UENUM()
enum class EPAMoveStatus : uint8
{
	Idle,
	Moving,
	Arrived,
	Stuck,
	Cancelled,
	Paused
};

/** Record of the most recent opportunistic in-path pickup (foliage/fiber or berry/edible). */
struct FPALastPickupInfo
{
	bool bValid = false;
	FString Item;
	FString Kind; // "berry" or "foliage"
	int32 Amount = 0;
	double GameTime = 0.0;
	FVector Position = FVector::ZeroVector;
};

/** Scheduled key release for native PlayerController::InputKey tap actions. */
struct FPAPendingKeyRelease
{
	FKey Key;
	float RemainingSeconds = 0.0f;
};

/**
 * Tick actor that drives the local player's pioneer like a real human player:
 * - Grounded movement (AddMovementInput, jumping, 16-ray ContextSteering obstacle avoidance, cliff safety - NO teleporting).
 * - Smooth interpolated camera look toward movement, targets, or explicit look requests.
 * - Real in-world hand-mining session against AFGResourceNode / AFGResourceDeposit.
 * - Opportunistic in-path pickup-while-walking for foliage (Leaves/Wood/Mycelia/Petals) and berries (Paleberry/Nut/Agaric),
 *   strictly along the current walking path with zero off-route detours.
 * - Clickable Slate HUD overlay for live-editable collection targets.
 * - Native PlayerController::InputKey tap release queue.
 * - Polls in-game chat for "/ai" commands and auto-pauses on manual WASD/jump input.
 */
UCLASS(NotPlaceable, Transient)
class APAAutopilotController : public AActor
{
	GENERATED_BODY()

public:
	static constexpr int32 NumObstacleRays = 16;
	static constexpr float ObstacleRayRangeCm = 450.0f;

	APAAutopilotController();

	void Init(UPARuntime* InRuntime) { Runtime = InRuntime; }

	static APAAutopilotController* FindOrSpawn(UPARuntime* InRuntime, UWorld* World);

	virtual void Tick(float DeltaSeconds) override;
	virtual void EndPlay(const EEndPlayReason::Type EndPlayReason) override;

	// Grounded movement (no teleport fallback)
	void SetMoveTarget(const FVector& Target, float AcceptanceRadius);
	void CancelMove(const FString& Reason);
	void StopMovementInput();

	// Smooth camera look
	void SetLookTarget(const FVector& Target, float DurationSeconds = 1.5f);
	void ClearLookTarget();

	// Real in-world mining session
	void StartPhysicalMining(AFGResourceNode* Node, int32 TargetCount, float MaxDurationSeconds);
	void StopPhysicalMining();
	bool IsMining() const { return bIsMining; }
	FString GetMiningNodeId() const;
	int32 GetMiningGained() const { return MiningGained; }

	// Native InputKey tap release scheduling
	void QueueKeyRelease(const FKey& Key, float HoldSeconds);

	// 16-ray horizontal chest-height clearance sweep (0.0 = clear at 450cm, 1.0 = blocked at 0cm)
	void ComputeObstacleRays(AFGCharacterPlayer* Pioneer, TArray<float>& OutRays) const;

	// Opportunistic in-path pickup status
	const FPALastPickupInfo& GetLastPickup() const { return LastPickup; }

	EPAMoveStatus GetMoveStatus() const { return MoveStatus; }
	bool HasMoveTarget() const { return bHasTarget; }
	FVector GetMoveTarget() const { return MoveTarget; }
	FString GetStatusString() const;
	static FString MoveStatusToString(EPAMoveStatus Status);

	AFGCharacterPlayer* GetPioneer() const;

private:
	void EnsureOverlayAttached();
	void RemoveOverlay();
	void TickPendingKeyReleases(APlayerController* PC, float DeltaSeconds);
	void PollChat();
	void RegisterChatCommand();
	bool IsManualMovementInput(const APlayerController* PC) const;
	void FaceTarget(AFGCharacterPlayer* Pioneer, APlayerController* PC, const FVector& Direction, float DeltaSeconds);
	FVector ComputeObstacleAvoidanceDir(AFGCharacterPlayer* Pioneer, const FVector& DesiredDir2D, float DeltaSeconds);
	void TickPhysicalMining(AFGCharacterPlayer* Pioneer, APlayerController* PC, float DeltaSeconds);
	void TickOpportunisticPickup(AFGCharacterPlayer* Pioneer, const FVector& MoveDir2D, float DeltaSeconds);
	static bool IsInImmediatePath(const FVector& PioneerLoc, const FVector& MoveDir2D, const FVector& TargetLoc, float MaxRadiusCm);

	UPROPERTY()
	TObjectPtr<UPARuntime> Runtime;

	// Slate HUD overlay
	TSharedPtr<SPACollectionOverlay> CollectionOverlay;
	TSharedPtr<SWidget> OverlayViewportWidget;

	// Scheduled InputKey tap releases
	TArray<FPAPendingKeyRelease> PendingKeyReleases;

	// Movement state
	bool bHasTarget = false;
	FVector MoveTarget = FVector::ZeroVector;
	float AcceptanceRadius = 200.0f;
	EPAMoveStatus MoveStatus = EPAMoveStatus::Idle;
	FVector SmoothedSteerDir2D = FVector::ZeroVector;
	float JumpCooldown = 0.0f;

	// Stuck detection (stops cleanly with Stuck - never teleports)
	FVector LastProgressLocation = FVector::ZeroVector;
	float TimeSinceProgress = 0.0f;
	bool bTriedStuckJump = false;

	// Smooth camera look target
	bool bHasLookTarget = false;
	FVector LookTarget = FVector::ZeroVector;
	float LookTimeRemaining = 0.0f;

	// Physical in-world mining state
	bool bIsMining = false;
	TWeakObjectPtr<AFGResourceNode> MiningNode;
	int32 MiningTargetCount = 0;
	int32 MiningGained = 0;
	float MiningElapsed = 0.0f;
	float MiningMaxDuration = 0.0f;
	int32 MiningBaselineCount = 0;
	bool bMiningUseKeyHeld = false;

	// Opportunistic in-path pickup-while-walking state
	float PickupScanCooldown = 0.0f;
	FPALastPickupInfo LastPickup;

	// Chat polling
	int32 LastSeenChatCount = -1;
	bool bChatCommandRegistered = false;
	float ChatRegisterRetry = 0.0f;
};
