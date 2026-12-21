// Copyright (c) 2026 Sora Shigotaku. MIT License.
#include "PAAutopilotController.h"

#include "PAChatCommand.h"
#include "PACollectionOverlay.h"
#include "PARuntime.h"
#include "Command/ChatCommandLibrary.h"
#include "Components/HierarchicalInstancedStaticMeshComponent.h"
#include "Engine/Engine.h"
#include "Engine/GameViewportClient.h"
#include "Engine/StaticMesh.h"
#include "Engine/World.h"
#include "EngineUtils.h"
#include "Equipment/FGEquipment.h"
#include "Equipment/FGResourceMiner.h"
#include "FGCharacterPlayer.h"
#include "FGChatManager.h"
#include "FGFoliageIdentifier.h"
#include "FGFoliagePickup.h"
#include "FGFoliageRemovalSubsystem.h"
#include "FGFoliageResourceUserData.h"
#include "FGInventoryComponent.h"
#include "FGCrate.h"
#include "FGItemPickup.h"
#include "FGItemPickup_Spawnable.h"
#include "FGUseableInterface.h"
#include "GameFramework/CharacterMovementComponent.h"
#include "GameFramework/PlayerController.h"
#include "InputCoreTypes.h"
#include "InputKeyEventArgs.h"
#include "Resources/FGItemDescriptor.h"
#include "Resources/FGResourceNode.h"
#include "Widgets/SWeakWidget.h"

namespace
{
	constexpr float StuckJumpSeconds = 1.8f;
	constexpr float StuckStopSeconds = 4.5f;
	constexpr float StuckMinProgressCm = 40.0f;
	constexpr float CtrlPhysicalMineRangeCm = 350.0f;
	constexpr double MiningYawLockHorizCm = 60.0;
	constexpr float PickupScanIntervalSec = 0.35f;
	constexpr float ImmediatePathRadiusCm = 280.0f;
	constexpr float ImmediateUnderfootRadiusCm = 150.0f;

	// Press/release the player's Use key (E) through the controller's normal input path,
	// exactly as if a human pressed or released it. Satisfactory maps Use to starting hand-mining.
	void SendUseKey(APlayerController* PC, bool bPressed)
	{
		if (!PC)
		{
			return;
		}
		PC->InputKey(FInputKeyEventArgs::CreateSimulated(EKeys::E, bPressed ? IE_Pressed : IE_Released, bPressed ? 1.0f : 0.0f));
	}

	// Aim the camera at a resource node during hand-mining.
	// Allows steep downward pitch (down to -85 deg) so the chisel trace stays on the node when
	// standing close, while locking yaw within 60 cm horizontally to prevent atan2(dy, dx) spinning.
	void AimAtMiningNode(AFGCharacterPlayer* Pioneer, APlayerController* PC, const FVector& Target, float DeltaSeconds, bool bSnap)
	{
		if (!PC || !Pioneer)
		{
			return;
		}
		const FVector Delta = Target - Pioneer->GetPawnViewLocation();
		const double HorizDist = Delta.Size2D();
		const FRotator Current = PC->GetControlRotation();

		const float DesiredPitch = static_cast<float>(FMath::Clamp(
			FMath::RadiansToDegrees(FMath::Atan2(Delta.Z, FMath::Max(HorizDist, 1.0))),
			-85.0,
			45.0));

		if (HorizDist < MiningYawLockHorizCm)
		{
			// Directly over the node: keep current yaw locked and only update downward pitch.
			const float NormPitch = FRotator::NormalizeAxis(Current.Pitch);
			const float NewPitch = bSnap ? DesiredPitch : FMath::FInterpTo(NormPitch, DesiredPitch, DeltaSeconds, 12.0f);
			PC->SetControlRotation(FRotator(NewPitch, Current.Yaw, 0.0f));
			return;
		}

		const float DesiredYaw = static_cast<float>(FMath::RadiansToDegrees(FMath::Atan2(Delta.Y, Delta.X)));
		if (bSnap)
		{
			PC->SetControlRotation(FRotator(DesiredPitch, DesiredYaw, 0.0f));
		}
		else
		{
			const float NormPitch = FRotator::NormalizeAxis(Current.Pitch);
			const float SmoothPitch = FMath::FInterpTo(NormPitch, DesiredPitch, DeltaSeconds, 12.0f);
			const FRotator SmoothYawRot = FMath::RInterpTo(
				FRotator(0.0f, Current.Yaw, 0.0f),
				FRotator(0.0f, DesiredYaw, 0.0f),
				DeltaSeconds,
				12.0f);
			PC->SetControlRotation(FRotator(SmoothPitch, SmoothYawRot.Yaw, 0.0f));
		}
	}

	FVector RayDirForSlot(int32 Slot, int32 NumSlots)
	{
		const float AngleDeg = (360.0f / static_cast<float>(NumSlots)) * static_cast<float>(Slot);
		return FRotator(0.0f, AngleDeg, 0.0f).RotateVector(FVector::ForwardVector);
	}

	bool IsOpportunisticPickupItem(const FString& ClassName)
	{
		return ClassName.Contains(TEXT("Berry")) ||
			ClassName.Contains(TEXT("Paleberry")) ||
			ClassName.Contains(TEXT("Nut")) ||
			ClassName.Contains(TEXT("BerylNut")) ||
			ClassName.Contains(TEXT("Shroom")) ||
			ClassName.Contains(TEXT("Agaric")) ||
			ClassName.Contains(TEXT("Leaves")) ||
			ClassName.Contains(TEXT("Wood")) ||
			ClassName.Contains(TEXT("Mycelia")) ||
			ClassName.Contains(TEXT("FlowerPetals"));
	}

	FString CleanItemName(TSubclassOf<UFGItemDescriptor> ItemClass)
	{
		if (!ItemClass)
		{
			return TEXT("Item");
		}
		const FText Display = UFGItemDescriptor::GetItemName(ItemClass);
		if (!Display.IsEmpty())
		{
			return Display.ToString();
		}
		FString Name = ItemClass->GetName();
		Name.RemoveFromEnd(TEXT("_C"));
		return Name;
	}
}

APAAutopilotController::APAAutopilotController()
{
	PrimaryActorTick.bCanEverTick = true;
	PrimaryActorTick.bStartWithTickEnabled = true;
	bReplicates = false;
	SetActorHiddenInGame(true);
	SetCanBeDamaged(false);
}

APAAutopilotController* APAAutopilotController::FindOrSpawn(UPARuntime* InRuntime, UWorld* World)
{
	return InRuntime ? InRuntime->GetController(World) : nullptr;
}

void APAAutopilotController::EndPlay(const EEndPlayReason::Type EndPlayReason)
{
	RemoveOverlay();
	StopPhysicalMining();
	Super::EndPlay(EndPlayReason);
}

void APAAutopilotController::EnsureOverlayAttached()
{
	if (OverlayViewportWidget.IsValid() || !Runtime || !GEngine || !GEngine->GameViewport || !GetPioneer())
	{
		return;
	}
	CollectionOverlay = SNew(SPACollectionOverlay)
		.Runtime(Runtime)
		.World(GetWorld());
	OverlayViewportWidget = SNew(SWeakWidget).Visibility(EVisibility::SelfHitTestInvisible).PossiblyNullContent(CollectionOverlay.ToSharedRef());
	GEngine->GameViewport->AddViewportWidgetContent(OverlayViewportWidget.ToSharedRef(), 50);
	UE_LOG(LogPioneerAutopilot, Log, TEXT("Attached clickable Collection Target Slate HUD overlay"));
}

void APAAutopilotController::RemoveOverlay()
{
	if (OverlayViewportWidget.IsValid() && GEngine && GEngine->GameViewport)
	{
		GEngine->GameViewport->RemoveViewportWidgetContent(OverlayViewportWidget.ToSharedRef());
	}
	OverlayViewportWidget.Reset();
	CollectionOverlay.Reset();
}

void APAAutopilotController::QueueKeyRelease(const FKey& Key, float HoldSeconds)
{
	if (!Key.IsValid())
	{
		return;
	}
	FPAPendingKeyRelease Entry;
	Entry.Key = Key;
	Entry.RemainingSeconds = FMath::Max(0.01f, HoldSeconds);
	PendingKeyReleases.Add(Entry);
}

void APAAutopilotController::TickPendingKeyReleases(APlayerController* PC, float DeltaSeconds)
{
	if (PendingKeyReleases.Num() == 0)
	{
		return;
	}
	for (int32 i = PendingKeyReleases.Num() - 1; i >= 0; --i)
	{
		PendingKeyReleases[i].RemainingSeconds -= DeltaSeconds;
		if (PendingKeyReleases[i].RemainingSeconds <= 0.0f)
		{
			if (PC)
			{
				PC->InputKey(FInputKeyEventArgs::CreateSimulated(PendingKeyReleases[i].Key, IE_Released, 0.0f));
			}
			PendingKeyReleases.RemoveAtSwap(i);
		}
	}
}

AFGCharacterPlayer* APAAutopilotController::GetPioneer() const
{
	UWorld* World = GetWorld();
	if (!World)
	{
		return nullptr;
	}
	for (FConstPlayerControllerIterator It = World->GetPlayerControllerIterator(); It; ++It)
	{
		APlayerController* PC = It->Get();
		if (PC && PC->IsLocalController())
		{
			if (AFGCharacterPlayer* Pioneer = Cast<AFGCharacterPlayer>(PC->GetPawn()))
			{
				return Pioneer;
			}
		}
	}
	return nullptr;
}

FString APAAutopilotController::MoveStatusToString(EPAMoveStatus Status)
{
	switch (Status)
	{
	case EPAMoveStatus::Moving: return TEXT("moving");
	case EPAMoveStatus::Arrived: return TEXT("arrived");
	case EPAMoveStatus::Stuck: return TEXT("stuck");
	case EPAMoveStatus::Cancelled: return TEXT("cancelled");
	case EPAMoveStatus::Paused: return TEXT("paused");
	default: return TEXT("idle");
	}
}

FString APAAutopilotController::GetStatusString() const
{
	return MoveStatusToString(MoveStatus);
}

void APAAutopilotController::SetMoveTarget(const FVector& Target, float InAcceptanceRadius)
{
	StopPhysicalMining();
	MoveTarget = Target;
	AcceptanceRadius = FMath::Max(50.0f, InAcceptanceRadius);
	bHasTarget = true;
	MoveStatus = EPAMoveStatus::Moving;
	TimeSinceProgress = 0.0f;
	bTriedStuckJump = false;
	SmoothedSteerDir2D = FVector::ZeroVector;
	if (AFGCharacterPlayer* Pioneer = GetPioneer())
	{
		LastProgressLocation = Pioneer->GetActorLocation();
	}
}

void APAAutopilotController::CancelMove(const FString& Reason)
{
	if (bHasTarget)
	{
		UE_LOG(LogPioneerAutopilot, Log, TEXT("Movement cancelled: %s"), *Reason);
	}
	bHasTarget = false;
	MoveStatus = EPAMoveStatus::Cancelled;
	SmoothedSteerDir2D = FVector::ZeroVector;
	StopMovementInput();
}

void APAAutopilotController::StopMovementInput()
{
	if (AFGCharacterPlayer* Pioneer = GetPioneer())
	{
		Pioneer->ConsumeMovementInputVector();
	}
}

void APAAutopilotController::SetLookTarget(const FVector& Target, float DurationSeconds)
{
	LookTarget = Target;
	bHasLookTarget = true;
	LookTimeRemaining = FMath::Clamp(DurationSeconds, 0.2f, 10.0f);
}

void APAAutopilotController::ClearLookTarget()
{
	bHasLookTarget = false;
	LookTimeRemaining = 0.0f;
}

void APAAutopilotController::StartPhysicalMining(AFGResourceNode* Node, int32 TargetCount, float MaxDurationSeconds)
{
	if (!Node)
	{
		return;
	}
	if (bIsMining)
	{
		StopPhysicalMining();
	}
	CancelMove(TEXT("starting physical mining"));
	MiningNode = Node;
	MiningTargetCount = FMath::Max(1, TargetCount);
	MiningGained = 0;
	MiningElapsed = 0.0f;
	MiningMaxDuration = FMath::Clamp(MaxDurationSeconds, 1.0f, 300.0f);
	bIsMining = true;
	ClearLookTarget();

	AFGCharacterPlayer* Pioneer = GetPioneer();
	if (!Pioneer)
	{
		return;
	}
	APlayerController* PC = Cast<APlayerController>(Pioneer->GetController());
	AimAtMiningNode(Pioneer, PC, Node->GetActorLocation(), 0.0f, true);

	FUseState UseState;
	IFGUseableInterface::Execute_StartIsLookedAt(Node, Pioneer, UseState);

	MiningBaselineCount = 0;
	if (UFGInventoryComponent* Inv = Pioneer->GetInventory())
	{
		MiningBaselineCount = Inv->GetNumItems(Node->GetResourceClass());
	}

	if (Runtime)
	{
		const FString ResName = CleanItemName(Node->GetResourceClass());
		Runtime->CollectionTarget.Resource = ResName;
		Runtime->CollectionTarget.Collected = MiningBaselineCount;
		if (!Runtime->CollectionTarget.bUserOverride)
		{
			Runtime->CollectionTarget.Target = MiningBaselineCount + MiningTargetCount;
		}
	}

	// Genuine hold-to-mine: Satisfactory's own chisel (AFGResourceMiner) auto-equips, plays the
	// chisel swings, shows the mining progress readout and grants ore on each completed cycle.
	AFGResourceMiner* Miner = Pioneer->GetActiveResourceMiner();
	if (!Miner)
	{
		UE_LOG(LogPioneerAutopilot, Warning, TEXT("Physical mining: pioneer has no resource miner (chisel); cannot hand-mine"));
		StopPhysicalMining();
		return;
	}
	Miner->AttemptAutoEquipAndStartMining(Node);
	// Hold the real Use key down cleanly for the entire session (no false-positive re-presses).
	SendUseKey(PC, true);
	bMiningUseKeyHeld = true;
	UE_LOG(LogPioneerAutopilot, Log, TEXT("Physical mining started with chisel on %s (target %d); Use key held"), *Node->GetName(), MiningTargetCount);
}

void APAAutopilotController::StopPhysicalMining()
{
	if (!bIsMining)
	{
		return;
	}
	AFGCharacterPlayer* Pioneer = GetPioneer();
	if (Pioneer)
	{
		if (AFGResourceMiner* Miner = Pioneer->GetActiveResourceMiner())
		{
			Miner->ForceStopMining();
		}
	}
	if (AFGResourceNode* Node = MiningNode.Get())
	{
		if (Pioneer)
		{
			FUseState UseState;
			IFGUseableInterface::Execute_StopIsLookedAt(Node, Pioneer, UseState);
		}
	}
	if (bMiningUseKeyHeld)
	{
		if (Pioneer)
		{
			SendUseKey(Cast<APlayerController>(Pioneer->GetController()), false);
		}
		bMiningUseKeyHeld = false;
	}
	UE_LOG(LogPioneerAutopilot, Log, TEXT("Physical mining stopped (gained %d, elapsed %.1fs)"), MiningGained, MiningElapsed);
	bIsMining = false;
	MiningNode.Reset();
}

FString APAAutopilotController::GetMiningNodeId() const
{
	if (bIsMining && MiningNode.IsValid())
	{
		return MiningNode->GetName();
	}
	return FString();
}

bool APAAutopilotController::IsManualMovementInput(const APlayerController* PC) const
{
	if (!PC)
	{
		return false;
	}
	static const FKey Keys[] = {
		EKeys::W, EKeys::A, EKeys::S, EKeys::D,
		EKeys::Up, EKeys::Down, EKeys::Left, EKeys::Right,
		EKeys::SpaceBar,
		EKeys::Gamepad_LeftX, EKeys::Gamepad_LeftY
	};
	for (const FKey& Key : Keys)
	{
		if (PC->IsInputKeyDown(Key))
		{
			return true;
		}
	}
	return false;
}

void APAAutopilotController::FaceTarget(AFGCharacterPlayer* Pioneer, APlayerController* PC, const FVector& Direction, float DeltaSeconds)
{
	if (!PC || Direction.IsNearlyZero())
	{
		return;
	}
	const FRotator Desired = Direction.Rotation();
	const FRotator Current = PC->GetControlRotation();
	const FRotator Target(FMath::Clamp(Desired.Pitch, -45.0f, 45.0f), Desired.Yaw, 0.0f);
	const FRotator Smoothed = FMath::RInterpTo(Current, Target, DeltaSeconds, 7.0f);
	PC->SetControlRotation(FRotator(Smoothed.Pitch, Smoothed.Yaw, 0.0f));
}

void APAAutopilotController::ComputeObstacleRays(AFGCharacterPlayer* Pioneer, TArray<float>& OutRays) const
{
	OutRays.Init(0.0f, NumObstacleRays);
	UWorld* World = GetWorld();
	if (!World || !Pioneer)
	{
		return;
	}

	FCollisionQueryParams Params(SCENE_QUERY_STAT(PioneerAutopilotObstacleRays), false, Pioneer);
	const FVector ChestStart = Pioneer->GetActorLocation() + FVector(0.0, 0.0, 35.0);

	for (int32 i = 0; i < NumObstacleRays; ++i)
	{
		const FVector RayDir = RayDirForSlot(i, NumObstacleRays);
		FHitResult Hit;
		if (World->LineTraceSingleByChannel(Hit, ChestStart, ChestStart + RayDir * ObstacleRayRangeCm, ECC_WorldStatic, Params))
		{
			const float NormDist = FMath::Clamp(Hit.Distance / ObstacleRayRangeCm, 0.0f, 1.0f);
			OutRays[i] = 1.0f - NormDist;
		}
	}
}

FVector APAAutopilotController::ComputeObstacleAvoidanceDir(AFGCharacterPlayer* Pioneer, const FVector& DesiredDir2D, float DeltaSeconds)
{
	UWorld* World = GetWorld();
	if (!World || !Pioneer || DesiredDir2D.IsNearlyZero())
	{
		return DesiredDir2D;
	}

	// 1. Lightweight 16-ray chest-height clearance sweep (ContextSteering danger map)
	TArray<float> RawDanger;
	ComputeObstacleRays(Pioneer, RawDanger);

	// Spread danger into adjacent slots so the pioneer glides around tree trunks and rocks
	// with > 60 cm lateral clearance well before contact.
	float Danger[NumObstacleRays];
	for (int32 i = 0; i < NumObstacleRays; ++i)
	{
		Danger[i] = RawDanger[i];
	}
	for (int32 i = 0; i < NumObstacleRays; ++i)
	{
		const float D = RawDanger[i];
		if (D > 0.05f)
		{
			const int32 Prev1 = (i - 1 + NumObstacleRays) % NumObstacleRays;
			const int32 Next1 = (i + 1) % NumObstacleRays;
			Danger[Prev1] = FMath::Max(Danger[Prev1], D * 0.65f);
			Danger[Next1] = FMath::Max(Danger[Next1], D * 0.65f);
			if (D > 0.55f) // closer than ~200 cm: widen clearance envelope further
			{
				const int32 Prev2 = (i - 2 + NumObstacleRays) % NumObstacleRays;
				const int32 Next2 = (i + 2) % NumObstacleRays;
				Danger[Prev2] = FMath::Max(Danger[Prev2], D * 0.35f);
				Danger[Next2] = FMath::Max(Danger[Next2], D * 0.35f);
			}
		}
	}

	// 2. ContextSteering interest map toward DesiredDir2D (plus subtle heading persistence
	// so the pioneer commits cleanly to one side of a centered trunk instead of oscillating).
	float Interest[NumObstacleRays];
	const bool bHavePrevDir = !SmoothedSteerDir2D.IsNearlyZero();
	for (int32 i = 0; i < NumObstacleRays; ++i)
	{
		const FVector SlotDir = RayDirForSlot(i, NumObstacleRays);
		const float GoalDot = FMath::Max(0.0f, static_cast<float>(FVector::DotProduct(SlotDir, DesiredDir2D)));
		const float PersistDot = bHavePrevDir
			? FMath::Max(0.0f, static_cast<float>(FVector::DotProduct(SlotDir, SmoothedSteerDir2D))) * 0.15f
			: 0.0f;
		Interest[i] = GoalDot + PersistDot;
	}

	// 3. Cliff safety check along candidate forward slots (don't step off sheer drops)
	FCollisionQueryParams Params(SCENE_QUERY_STAT(PioneerAutopilotObstacle), false, Pioneer);
	const FVector Loc = Pioneer->GetActorLocation();
	const FVector ChestStart = Loc + FVector(0.0, 0.0, 35.0);
	const FVector KneeStart = Loc - FVector(0.0, 0.0, 35.0);

	// Jump small low obstacles (knee blocked, chest clear, ground ahead)
	FHitResult FwdChestHit, FwdKneeHit, CliffHit;
	const bool bFwdChest = World->LineTraceSingleByChannel(FwdChestHit, ChestStart, ChestStart + DesiredDir2D * 220.0, ECC_WorldStatic, Params);
	const bool bFwdKnee = World->LineTraceSingleByChannel(FwdKneeHit, KneeStart, KneeStart + DesiredDir2D * 180.0, ECC_WorldStatic, Params);
	const FVector AheadProbe = ChestStart + DesiredDir2D * 160.0;
	const bool bGroundAhead = World->LineTraceSingleByChannel(CliffHit, AheadProbe, AheadProbe - FVector(0.0, 0.0, 420.0), ECC_WorldStatic, Params);

	if (bFwdKnee && !bFwdChest && bGroundAhead && JumpCooldown <= 0.0f)
	{
		Pioneer->Jump();
		JumpCooldown = 0.9f;
	}

	if (!bGroundAhead)
	{
		// Mark forward-facing slots as dangerous if there is a sheer drop ahead
		for (int32 i = 0; i < NumObstacleRays; ++i)
		{
			if (FVector::DotProduct(RayDirForSlot(i, NumObstacleRays), DesiredDir2D) > 0.65)
			{
				Danger[i] = FMath::Max(Danger[i], 0.95f);
			}
		}
	}

	// 4. BasicContextCombinator: relative-to-minimum danger masking + soft attenuation
	float LowestDanger = TNumericLimits<float>::Max();
	for (int32 i = 0; i < NumObstacleRays; ++i)
	{
		LowestDanger = FMath::Min(LowestDanger, Danger[i]);
	}
	constexpr float DangerMaskThreshold = 0.12f;
	float Context[NumObstacleRays];
	int32 BestSlot = INDEX_NONE;
	float BestScore = -1.0f;
	for (int32 i = 0; i < NumObstacleRays; ++i)
	{
		if (Danger[i] > LowestDanger + DangerMaskThreshold)
		{
			Context[i] = 0.0f;
		}
		else
		{
			Context[i] = Interest[i] * FMath::Max(0.0f, 1.0f - Danger[i] * 1.15f);
		}
		if (Context[i] > BestScore)
		{
			BestScore = Context[i];
			BestSlot = i;
		}
	}

	// 5. Parabolic sub-slot interpolation around argmax for smooth continuous steering
	FVector ChosenDir2D = DesiredDir2D;
	if (BestSlot != INDEX_NONE && BestScore > 0.001f)
	{
		const float A = Context[(BestSlot - 1 + NumObstacleRays) % NumObstacleRays];
		const float B = Context[BestSlot];
		const float C = Context[(BestSlot + 1) % NumObstacleRays];
		const float Denom = A - 2.0f * B + C;
		const float Offset = FMath::IsNearlyZero(Denom) ? 0.0f : FMath::Clamp(0.5f * (A - C) / Denom, -0.5f, 0.5f);
		const float AngleDeg = (360.0f / static_cast<float>(NumObstacleRays)) * (static_cast<float>(BestSlot) + Offset);
		ChosenDir2D = FRotator(0.0f, AngleDeg, 0.0f).RotateVector(FVector::ForwardVector).GetSafeNormal2D();
	}

	// 6. Smooth angular turn rate (PlanarDirectionSimpleSmoothing style)
	if (SmoothedSteerDir2D.IsNearlyZero())
	{
		SmoothedSteerDir2D = ChosenDir2D;
	}
	else
	{
		const FRotator CurRot = SmoothedSteerDir2D.Rotation();
		const FRotator TargetRot = ChosenDir2D.Rotation();
		const FRotator SmoothRot = FMath::RInterpTo(CurRot, TargetRot, DeltaSeconds, 7.5f);
		SmoothedSteerDir2D = SmoothRot.Vector().GetSafeNormal2D();
	}
	return SmoothedSteerDir2D;
}

bool APAAutopilotController::IsInImmediatePath(const FVector& PioneerLoc, const FVector& MoveDir2D, const FVector& TargetLoc, float MaxRadiusCm)
{
	const FVector Delta = TargetLoc - PioneerLoc;
	if (FMath::Abs(Delta.Z) > 180.0)
	{
		return false;
	}
	const double Dist2D = Delta.Size2D();
	if (Dist2D > MaxRadiusCm)
	{
		return false;
	}
	if (Dist2D <= ImmediateUnderfootRadiusCm)
	{
		return true;
	}
	const FVector DirToTarget2D = FVector(Delta.X, Delta.Y, 0.0).GetSafeNormal2D();
	return FVector::DotProduct(MoveDir2D, DirToTarget2D) >= 0.25;
}

void APAAutopilotController::TickOpportunisticPickup(AFGCharacterPlayer* Pioneer, const FVector& MoveDir2D, float DeltaSeconds)
{
	if (!Runtime || !Runtime->bOpportunisticPickup || !Pioneer)
	{
		return;
	}
	PickupScanCooldown -= DeltaSeconds;
	if (PickupScanCooldown > 0.0f)
	{
		return;
	}
	PickupScanCooldown = PickupScanIntervalSec;

	UWorld* World = GetWorld();
	if (!World)
	{
		return;
	}
	const FVector PioneerLoc = Pioneer->GetActorLocation();

	// 1. Berries / edibles / natural item pickups directly in the immediate path (zero detours)
	for (TActorIterator<AFGItemPickup> It(World); It; ++It)
	{
		AFGItemPickup* Pickup = *It;
		if (!Pickup || Pickup->IsPickedUp() || !Pickup->CanBePickedUp(Pioneer))
		{
			continue;
		}
		if (!IsInImmediatePath(PioneerLoc, MoveDir2D, Pickup->GetActorLocation(), ImmediatePathRadiusCm))
		{
			continue;
		}
		TSubclassOf<UFGItemDescriptor> ItemClass = Pickup->GetPickupItemClass();
		if (!ItemClass)
		{
			continue;
		}
		const FString ClassName = ItemClass->GetName();
		// Dropped resources (AFGItemPickup_Spawnable: ore/ingots/parts dropped by the player, creatures or belts)
		// are collected too; natural pickups stay limited to berries/nuts/shrooms.
		const bool bDroppedItem = Pickup->IsA<AFGItemPickup_Spawnable>();
		if (!bDroppedItem && !IsOpportunisticPickupItem(ClassName))
		{
			continue;
		}
		const int32 NumItems = FMath::Max(1, Pickup->GetNumItems());
		const FString ItemLabel = CleanItemName(ItemClass);
		const FVector PickupPos = Pickup->GetActorLocation();

		Pioneer->PickUpItem(Pickup);

		LastPickup.bValid = true;
		LastPickup.Item = ItemLabel;
		LastPickup.Kind = bDroppedItem ? TEXT("dropped_item") : TEXT("berry");
		LastPickup.Amount = NumItems;
		LastPickup.GameTime = World->GetTimeSeconds();
		LastPickup.Position = PickupPos;
		return;
	}

	// 1b. Death crate (his own dropped inventory after dying) within close walking reach: loot stacks into the
	// inventory without stopping, the same way pressing E on the crate moves items. Never touches dismantle crates.
	if (UFGInventoryComponent* Inv = Pioneer->GetInventory())
	{
		for (TActorIterator<AFGCrate> It(World); It; ++It)
		{
			AFGCrate* Crate = *It;
			if (!IsValid(Crate) || Crate->GetCrateType() != EFGCrateType::CT_DeathCrate)
			{
				continue;
			}
			if (!IsInImmediatePath(PioneerLoc, MoveDir2D, Crate->GetActorLocation(), ImmediatePathRadiusCm))
			{
				continue;
			}
			UFGInventoryComponent* CrateInv = Crate->GetInventory();
			if (!CrateInv)
			{
				continue;
			}
			int32 TotalGained = 0;
			FString FirstItem;
			for (int32 Idx = 0; Idx < CrateInv->GetSizeLinear(); ++Idx)
			{
				FInventoryStack Stack;
				if (!CrateInv->GetStackFromIndex(Idx, Stack) || !Stack.HasItems() || !Stack.Item.GetItemClass())
				{
					continue;
				}
				const int32 Added = Inv->AddStack(Stack, true);
				if (Added > 0)
				{
					CrateInv->RemoveFromIndex(Idx, Added);
					TotalGained += Added;
					if (FirstItem.IsEmpty())
					{
						FirstItem = CleanItemName(Stack.Item.GetItemClass());
					}
				}
			}
			if (TotalGained > 0)
			{
				LastPickup.bValid = true;
				LastPickup.Item = FirstItem;
				LastPickup.Kind = TEXT("death_crate");
				LastPickup.Amount = TotalGained;
				LastPickup.GameTime = World->GetTimeSeconds();
				LastPickup.Position = Crate->GetActorLocation();
			}
		}
	}

	// 2. Pickupable foliage (Leaves, Wood, Mycelia, Flower Petals) directly in the immediate path
	AFGFoliageRemovalSubsystem* FoliageSub = AFGFoliageRemovalSubsystem::Get(World);
	AFGFoliagePickup* FoliageProxy = Pioneer->GetFoliagePickupProxy();
	if (FoliageSub && FoliageProxy && FoliageProxy->CanPickUpFoliageCurrently())
	{
		const FVector SearchCenter = PioneerLoc + MoveDir2D * 90.0;
		UHierarchicalInstancedStaticMeshComponent* OutComp = nullptr;
		int32 OutInstId = INDEX_NONE;
		FVector OutInstLoc = FVector::ZeroVector;
		TEnumAsByte<EProximityEffectTypes> OutProxType = EProximityEffectTypes::PET_None;

		if (FoliageSub->GetClosestFoliage(SearchCenter, 260.0f, UFGFoliageIdentifier_Pickupable::StaticClass(), OutComp, OutInstId, OutInstLoc, OutProxType)
			&& OutComp && OutInstId != INDEX_NONE
			&& IsInImmediatePath(PioneerLoc, MoveDir2D, OutInstLoc, ImmediatePathRadiusCm))
		{
			UStaticMesh* Mesh = OutComp->GetStaticMesh();
			UFGFoliageResourceUserData* FoliageData = Mesh ? Mesh->GetAssetUserData<UFGFoliageResourceUserData>() : nullptr;
			UFGInventoryComponent* Inv = Pioneer->GetInventory();
			APlayerController* PC = Cast<APlayerController>(Pioneer->GetController());
			if (FoliageData && Inv && PC)
			{
				const FFoliageInstanceStableId StableId = FoliageSub->GetStableInstanceId(OutComp, OutInstId);
				if (FoliageSub->RemoveFoliageInstance(PC, StableId))
				{
					FoliageProxy->BroadcastPickup(Mesh, OutInstLoc);
					const uint32 Seed = AFGFoliageRemovalSubsystem::HashFoliageInstanceLocation(OutInstLoc);
					FString FirstItem = TEXT("Leaves");
					int32 TotalGained = 0;
					for (const FItemDropWithChance& DropChance : FoliageData->GetPickupItems())
					{
						if (DropChance.Drop.ItemClass && DropChance.ShouldDrop(Seed))
						{
							const int32 Amt = FMath::Max(1, DropChance.Drop.GetRandomItemAmount(Seed));
							FInventoryStack Stack(Amt, DropChance.Drop.ItemClass);
							const int32 Added = Inv->AddStack(Stack, true);
							if (Added > 0)
							{
								if (TotalGained == 0)
								{
									FirstItem = CleanItemName(DropChance.Drop.ItemClass);
								}
								TotalGained += Added;
							}
						}
					}
					LastPickup.bValid = true;
					LastPickup.Item = FirstItem;
					LastPickup.Kind = TEXT("foliage");
					LastPickup.Amount = FMath::Max(1, TotalGained);
					LastPickup.GameTime = World->GetTimeSeconds();
					LastPickup.Position = OutInstLoc;
				}
			}
		}
	}
}

void APAAutopilotController::TickPhysicalMining(AFGCharacterPlayer* Pioneer, APlayerController* PC, float DeltaSeconds)
{
	if (!bIsMining)
	{
		return;
	}
	AFGResourceNode* Node = MiningNode.Get();
	if (!Node || !Pioneer || (Runtime && Runtime->bAutopilotPaused))
	{
		StopPhysicalMining();
		return;
	}
	const double Dist = FVector::Dist(Pioneer->GetActorLocation(), Node->GetActorLocation());
	if (Dist > CtrlPhysicalMineRangeCm)
	{
		StopPhysicalMining();
		return;
	}

	// Keep camera smoothly aimed at the node with steep downward pitch allowed and yaw locked
	// when standing directly over the node (< 60 cm horizontally).
	AimAtMiningNode(Pioneer, PC, Node->GetActorLocation(), DeltaSeconds, false);

	MiningElapsed += DeltaSeconds;

	// Count ore the chisel itself delivered (no direct extraction here).
	int32 CurrentTotal = MiningBaselineCount;
	if (UFGInventoryComponent* Inv = Pioneer->GetInventory())
	{
		CurrentTotal = Inv->GetNumItems(Node->GetResourceClass());
		MiningGained = FMath::Max(MiningGained, CurrentTotal - MiningBaselineCount);
	}

	// Keep the live HUD overlay in sync and honor live user edits immediately with zero restart.
	if (Runtime)
	{
		Runtime->CollectionTarget.Collected = CurrentTotal;
		if (Runtime->CollectionTarget.bUserOverride && Runtime->CollectionTarget.Target > 0)
		{
			if (CurrentTotal >= Runtime->CollectionTarget.Target)
			{
				StopPhysicalMining();
				return;
			}
			const int32 DesiredDelta = FMath::Max(1, Runtime->CollectionTarget.Target - MiningBaselineCount);
			if (DesiredDelta != MiningTargetCount)
			{
				MiningTargetCount = DesiredDelta;
			}
		}
	}

	if (MiningGained >= MiningTargetCount || MiningElapsed >= MiningMaxDuration || !Node->HasAnyResources())
	{
		StopPhysicalMining();
		return;
	}

	// Use key stays cleanly held until target reached, max duration, node depleted, or stopped.
	// (False-positive 1.5s chisel-not-active re-press loop intentionally removed.)
}

void APAAutopilotController::Tick(float DeltaSeconds)
{
	Super::Tick(DeltaSeconds);

	UWorld* World = GetWorld();
	if (!World || !Runtime)
	{
		return;
	}

	EnsureOverlayAttached();

	if (JumpCooldown > 0.0f)
	{
		JumpCooldown = FMath::Max(0.0f, JumpCooldown - DeltaSeconds);
	}

	if (!bChatCommandRegistered)
	{
		ChatRegisterRetry -= DeltaSeconds;
		if (ChatRegisterRetry <= 0.0f)
		{
			RegisterChatCommand();
			ChatRegisterRetry = 2.0f;
		}
	}

	PollChat();

	AFGCharacterPlayer* Pioneer = GetPioneer();
	if (!Pioneer)
	{
		return;
	}
	APlayerController* PC = Cast<APlayerController>(Pioneer->GetController());

	// Always service scheduled InputKey tap releases even when autopilot is paused.
	TickPendingKeyReleases(PC, DeltaSeconds);

	// Auto-pause when the player presses movement keys while autopilot is active.
	if (!Runtime->bAutopilotPaused && Runtime->bAutoPauseOnManualInput && (bHasTarget || bIsMining) && IsManualMovementInput(PC))
	{
		Runtime->SetPaused(true, TEXT("Manual movement input detected"));
		StopPhysicalMining();
		bHasTarget = false;
		MoveStatus = EPAMoveStatus::Paused;
		StopMovementInput();
		return;
	}

	if (Runtime->bAutopilotPaused)
	{
		if (bIsMining)
		{
			StopPhysicalMining();
		}
		if (bHasTarget)
		{
			MoveStatus = EPAMoveStatus::Paused;
		}
		return;
	}

	// Smooth camera look target (when not actively walking). While mining, TickPhysicalMining
	// owns the camera so the clamped look does not pull the view off the node.
	if (bHasLookTarget && !bIsMining)
	{
		LookTimeRemaining -= DeltaSeconds;
		const FVector AimDir = (LookTarget - Pioneer->GetPawnViewLocation()).GetSafeNormal();
		FaceTarget(Pioneer, PC, AimDir, DeltaSeconds);
		if (LookTimeRemaining <= 0.0f)
		{
			bHasLookTarget = false;
		}
	}

	// Active real in-world mining session
	if (bIsMining)
	{
		TickPhysicalMining(Pioneer, PC, DeltaSeconds);
		return;
	}

	if (!bHasTarget)
	{
		// Still walking without a controller move target (e.g. combat strafing with A/D): keep collecting in-path.
		const FVector Velocity2D = Pioneer->GetVelocity().GetSafeNormal2D();
		if (!Velocity2D.IsNearlyZero() && Pioneer->GetVelocity().Size2D() > 50.0)
		{
			TickOpportunisticPickup(Pioneer, Velocity2D, DeltaSeconds);
		}
		return;
	}

	const FVector CurrentLoc = Pioneer->GetActorLocation();
	const FVector ToTarget = MoveTarget - CurrentLoc;
	const double Dist2D = ToTarget.Size2D();
	const double Dist3D = ToTarget.Size();

	if (Dist2D <= AcceptanceRadius && FMath::Abs(ToTarget.Z) <= FMath::Max(AcceptanceRadius * 1.5f, 300.0f))
	{
		bHasTarget = false;
		MoveStatus = EPAMoveStatus::Arrived;
		StopMovementInput();
		return;
	}

	const FVector DesiredDir2D = FVector(ToTarget.X, ToTarget.Y, 0.0).GetSafeNormal2D();
	const FVector SteerDir2D = ComputeObstacleAvoidanceDir(Pioneer, DesiredDir2D, DeltaSeconds);

	Pioneer->AddMovementInput(SteerDir2D, 1.0f);
	FaceTarget(Pioneer, PC, FVector(SteerDir2D.X, SteerDir2D.Y, FMath::Clamp(ToTarget.Z / FMath::Max(Dist3D, 1.0), -0.35, 0.35)).GetSafeNormal(), DeltaSeconds);

	// Opportunistic pickup-while-walking strictly in the immediate path (zero detours)
	TickOpportunisticPickup(Pioneer, SteerDir2D, DeltaSeconds);

	// Stuck detection - tries a jump first, then stops cleanly as Stuck (NEVER teleports!)
	if (FVector::Dist2D(CurrentLoc, LastProgressLocation) >= StuckMinProgressCm)
	{
		LastProgressLocation = CurrentLoc;
		TimeSinceProgress = 0.0f;
		bTriedStuckJump = false;
	}
	else
	{
		TimeSinceProgress += DeltaSeconds;
		if (TimeSinceProgress >= StuckJumpSeconds && !bTriedStuckJump)
		{
			bTriedStuckJump = true;
			if (JumpCooldown <= 0.0f)
			{
				Pioneer->Jump();
				JumpCooldown = 1.0f;
			}
		}
		else if (TimeSinceProgress >= StuckStopSeconds)
		{
			bHasTarget = false;
			MoveStatus = EPAMoveStatus::Stuck;
			StopMovementInput();
		}
	}
}

void APAAutopilotController::RegisterChatCommand()
{
	if (AChatCommandSubsystem* Subsystem = AChatCommandSubsystem::Get(this))
	{
		Subsystem->RegisterCommand(TEXT("PioneerAutopilot"), APAChatCommand::StaticClass());
		bChatCommandRegistered = true;
		UE_LOG(LogPioneerAutopilot, Log, TEXT("Registered /ai chat command"));
	}
}

void APAAutopilotController::PollChat()
{
	AFGChatManager* ChatMgr = AFGChatManager::Get(GetWorld());
	if (!ChatMgr || !Runtime)
	{
		return;
	}
	TArray<FChatMessageStruct> Messages;
	ChatMgr->GetReceivedChatMessages(Messages);
	if (LastSeenChatCount < 0)
	{
		LastSeenChatCount = Messages.Num();
		return;
	}
	if (Messages.Num() < LastSeenChatCount)
	{
		LastSeenChatCount = 0;
	}
	for (int32 i = LastSeenChatCount; i < Messages.Num(); ++i)
	{
		const FChatMessageStruct& M = Messages[i];
		if (M.MessageType == EFGChatMessageType::CMT_PlayerMessage)
		{
			Runtime->HandleChatLine(M.MessageSender.ToString(), M.MessageText.ToString());
		}
	}
	LastSeenChatCount = Messages.Num();
}
