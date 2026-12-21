// Copyright (c) 2026 Sora Shigotaku. MIT License.
#pragma once

#include "CoreMinimal.h"
#include "Dom/JsonObject.h"

class AFGBuildable;
class AFGBuildableTradingPost;
class AFGCharacterPlayer;
class UFGInventoryComponent;
class UFGItemDescriptor;
class UFGRecipe;
class UFGSchematic;
class UFGWorkBench;
class UPARuntime;
class UWorld;

struct FPAResponse
{
	int32 StatusCode = 200;
	FString JsonBody;

	static FPAResponse Ok(const FString& Message, TSharedPtr<FJsonObject> Data = nullptr);
	static FPAResponse Error(int32 StatusCode, const FString& ErrorMessage);
};

/**
 * Game-thread bridge between HTTP/chat and the Satisfactory world.
 * Every method must run on the game thread (FPAHttpServer guarantees this).
 * Every action enforces human-like physical play from the local pioneer's camera:
 * - Grounded walking & obstacle avoidance (no teleporting).
 * - In-range camera-aimed mining, workbench crafting, HUB interaction, and Build Gun hologram placement.
 */
class FPAWorldBridge
{
public:
	explicit FPAWorldBridge(UPARuntime* InRuntime) : Runtime(InRuntime) {}

	// Read-only & control endpoints
	FPAResponse Health();
	FPAResponse BuildState(bool bPeekCommands = false);
	FPAResponse PostChat(const TSharedPtr<FJsonObject>& Body);
	FPAResponse Autopilot(const TSharedPtr<FJsonObject>& Body);
	FPAResponse QueueCommand(const TSharedPtr<FJsonObject>& Body);
	FPAResponse GetCollectionTarget();
	FPAResponse PostCollectionTarget(const TSharedPtr<FJsonObject>& Body);
	FPAResponse InputKey(const TSharedPtr<FJsonObject>& Body);

	// Grounded movement & camera look
	FPAResponse Move(const TSharedPtr<FJsonObject>& Body);
	FPAResponse PhysicalLook(const TSharedPtr<FJsonObject>& Body);

	// Physical in-world actions (also bound to legacy /api/action/* and /api/build/* routes)
	FPAResponse Mine(const TSharedPtr<FJsonObject>& Body);
	FPAResponse PhysicalInteract(const TSharedPtr<FJsonObject>& Body);
	FPAResponse Craft(const TSharedPtr<FJsonObject>& Body);
	FPAResponse Build(const TSharedPtr<FJsonObject>& Body);
	FPAResponse Dismantle(const TSharedPtr<FJsonObject>& Body);
	FPAResponse Milestone(const TSharedPtr<FJsonObject>& Body);

	// POST /api/respawn: trigger Satisfactory's own respawn flow (AFGPlayerController::StartRespawn)
	FPAResponse Respawn(const TSharedPtr<FJsonObject>& Body);

	// POST /api/load {"save": name}: reload a save file (default "zero") via AFGAdminInterface::LoadGameByName
	FPAResponse LoadSave(const TSharedPtr<FJsonObject>& Body);

	// POST /api/physical/equip_hand: move an inventory item (e.g. Paleberry) into the hand slot (ES_ARMS)
	FPAResponse EquipHand(const TSharedPtr<FJsonObject>& Body);

	// v2 factory inspection & physical Build Gun construction endpoints (PAFactoryBridge.cpp)
	FPAResponse GetRecipes(const TSharedPtr<FJsonObject>& Body);
	FPAResponse GetWorldNodes(const TSharedPtr<FJsonObject>& Body);
	FPAResponse GetFactoryLayout(const TSharedPtr<FJsonObject>& Body);
	FPAResponse BuildPlace(const TSharedPtr<FJsonObject>& Body);
	FPAResponse BuildSetRecipe(const TSharedPtr<FJsonObject>& Body);
	FPAResponse BuildConveyor(const TSharedPtr<FJsonObject>& Body);
	FPAResponse BuildWire(const TSharedPtr<FJsonObject>& Body);

private:
	UPARuntime* Runtime = nullptr;

	static UWorld* GetGameWorld();
	static AFGCharacterPlayer* GetPioneer(UWorld* World);
	static bool IsNoCostMode(UWorld* World);
	static bool IsBuildRecipe(TSubclassOf<UFGRecipe> Recipe);
	static UFGWorkBench* FindNearestWorkBench(UWorld* World, const FVector& FromLoc, AActor*& OutActor, double& OutDist);
	static AFGBuildableTradingPost* FindPlacedHub(UWorld* World, const FVector& FromLoc, FVector& OutInteractLoc, double& OutDist);

	static FString NormalizeClassName(const UClass* Class);
	static FString ItemShortName(TSubclassOf<UFGItemDescriptor> ItemClass);
	static FString RecipeShortName(TSubclassOf<UFGRecipe> RecipeClass);
	static FString SchematicShortName(TSubclassOf<UFGSchematic> SchematicClass);

	static TSharedPtr<FJsonObject> MakeVectorJson(const FVector& Vec);
	static TSharedPtr<FJsonObject> MakeRotatorJson(const FRotator& Rot);
	static TSharedPtr<FJsonObject> MakeCollectionTargetJson(const UPARuntime* RT);
	static bool ReadVectorJson(const TSharedPtr<FJsonObject>& Body, FVector& Out);
	static TArray<TSharedPtr<FJsonValue>> ItemAmountsJson(const TArray<struct FItemAmount>& Items);
	static TSharedPtr<FJsonObject> SerializeBuildableJson(AFGBuildable* Buildable);
	static AFGBuildable* FindBuildableById(UWorld* World, const FString& BuildingId);

	TSubclassOf<UFGRecipe> FindAvailableRecipe(UWorld* World, const FString& Name, bool bBuildRecipesOnly) const;
	TSubclassOf<UFGRecipe> FindBestConveyorRecipe(UWorld* World, const FString& Requested) const;
	TSubclassOf<UFGSchematic> FindSchematic(UWorld* World, const FString& Name) const;
};
