// Copyright (c) 2026 Sora Shigotaku. MIT License.
#include "PARuntime.h"

#include "PAAutopilotController.h"
#include "Engine/World.h"


void UPARuntime::SetCollectionTargetFromHUD(int32 NewTarget)
{
	const int32 Clamped = FMath::Clamp(NewTarget, 1, 10000);
	CollectionTarget.Target = Clamped;
	CollectionTarget.bUserOverride = true;
	CollectionTarget.Revision++;
	UE_LOG(LogPioneerAutopilot, Log, TEXT("Collection target updated from HUD: %s -> %d (rev %d)"),
		*CollectionTarget.Resource, CollectionTarget.Target, CollectionTarget.Revision);
}

void UPARuntime::QueueCommand(const FString& Sender, const FString& Text)
{
	const FString Trimmed = Text.TrimStartAndEnd();
	if (Trimmed.IsEmpty())
	{
		return;
	}
	FPACommand Cmd;
	Cmd.Id = NextCommandId++;
	Cmd.Sender = Sender.IsEmpty() ? TEXT("Player") : Sender;
	Cmd.Text = Trimmed;
	if (Controller.IsValid() && Controller->GetWorld())
	{
		Cmd.GameTime = Controller->GetWorld()->GetTimeSeconds();
	}
	PendingCommands.Add(MoveTemp(Cmd));
	UE_LOG(LogPioneerAutopilot, Log, TEXT("Queued /ai command #%d from %s: %s"), Cmd.Id, *Cmd.Sender, *Cmd.Text);
}

TArray<FPACommand> UPARuntime::DrainCommands()
{
	TArray<FPACommand> Out = MoveTemp(PendingCommands);
	PendingCommands.Reset();
	return Out;
}

bool UPARuntime::HandleChatLine(const FString& Sender, const FString& Text)
{
	FString Trimmed = Text.TrimStartAndEnd();
	if (Trimmed.StartsWith(TEXT("/ai "), ESearchCase::IgnoreCase))
	{
		QueueCommand(Sender, Trimmed.Mid(4));
		return true;
	}
	if (Trimmed.Equals(TEXT("/ai"), ESearchCase::IgnoreCase))
	{
		QueueCommand(Sender, TEXT("status"));
		return true;
	}
	return false;
}

APAAutopilotController* UPARuntime::GetController(UWorld* World)
{
	if (!World)
	{
		return nullptr;
	}
	if (Controller.IsValid() && Controller->GetWorld() == World)
	{
		return Controller.Get();
	}
	FActorSpawnParameters Params;
	Params.SpawnCollisionHandlingOverride = ESpawnActorCollisionHandlingMethod::AlwaysSpawn;
	APAAutopilotController* Spawned = World->SpawnActor<APAAutopilotController>(Params);
	if (Spawned)
	{
		Spawned->Init(this);
		Controller = Spawned;
	}
	return Spawned;
}

void UPARuntime::SetPaused(bool bPaused, const FString& Reason)
{
	bAutopilotPaused = bPaused;
	PauseReason = bPaused ? Reason : FString();
	UE_LOG(LogPioneerAutopilot, Log, TEXT("Autopilot %s (%s)"), bPaused ? TEXT("paused") : TEXT("resumed"), *Reason);
}
