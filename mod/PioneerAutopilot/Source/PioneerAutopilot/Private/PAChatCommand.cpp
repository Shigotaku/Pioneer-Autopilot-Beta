// Copyright (c) 2026 Sora Shigotaku. MIT License.
#include "PAChatCommand.h"

#include "Command/CommandSender.h"
#include "PAAutopilotController.h"
#include "PARuntime.h"
#include "PioneerAutopilotModule.h"

APAChatCommand::APAChatCommand()
{
	CommandName = TEXT("ai");
	MinNumberOfArguments = 0;
	bOnlyUsableByPlayer = false;
	Usage = FText::FromString(TEXT("/ai <command> | /ai plan-factory <item> [rate] | /ai build-factory <item> [rate] | /ai pause | /ai resume | /ai stop | /ai status"));
}

EExecutionStatus APAChatCommand::ExecuteCommand_Implementation(UCommandSender* Sender, const TArray<FString>& Arguments, const FString& Label)
{
	UPARuntime* Runtime = FPioneerAutopilotModule::Get().GetRuntime();
	if (!Runtime)
	{
		return EExecutionStatus::UNCOMPLETED;
	}

	const FString Joined = FString::Join(Arguments, TEXT(" ")).TrimStartAndEnd();
	const FString Verb = Arguments.Num() > 0 ? Arguments[0].ToLower() : TEXT("status");
	const FString SenderName = Sender ? Sender->GetSenderName() : TEXT("Player");

	APAAutopilotController* Controller = APAAutopilotController::FindOrSpawn(Runtime, GetWorld());

	if (Verb == TEXT("pause"))
	{
		Runtime->SetPaused(true, TEXT("/ai pause"));
		if (Sender) { Sender->SendChatMessage(TEXT("[Autopilot] Paused. Type /ai resume to continue.")); }
		return EExecutionStatus::COMPLETED;
	}
	if (Verb == TEXT("resume"))
	{
		Runtime->SetPaused(false, TEXT("/ai resume"));
		if (Sender) { Sender->SendChatMessage(TEXT("[Autopilot] Resumed.")); }
		return EExecutionStatus::COMPLETED;
	}
	if (Verb == TEXT("stop"))
	{
		if (Controller) { Controller->CancelMove(TEXT("/ai stop")); }
		Runtime->SetPaused(true, TEXT("/ai stop"));
		if (Sender) { Sender->SendChatMessage(TEXT("[Autopilot] Stopped and paused.")); }
		return EExecutionStatus::COMPLETED;
	}
	if (Verb == TEXT("status") && Arguments.Num() <= 1)
	{
		const FString Move = Controller ? Controller->GetStatusString() : TEXT("idle");
		if (Sender)
		{
			Sender->SendChatMessage(FString::Printf(TEXT("[Autopilot] %s, movement: %s, pending commands: %d"),
				Runtime->bAutopilotPaused ? TEXT("paused") : TEXT("running"), *Move, Runtime->NumPendingCommands()));
		}
		return EExecutionStatus::COMPLETED;
	}

	Runtime->QueueCommand(SenderName, Joined);
	if (Sender)
	{
		if (Verb == TEXT("plan-factory") || Verb == TEXT("build-factory"))
		{
			Sender->SendChatMessage(FString::Printf(TEXT("[Autopilot] Queued factory task: %s"), *Joined));
		}
		else
		{
			Sender->SendChatMessage(FString::Printf(TEXT("[Autopilot] Got it: %s"), *Joined));
		}
	}
	return EExecutionStatus::COMPLETED;
}
