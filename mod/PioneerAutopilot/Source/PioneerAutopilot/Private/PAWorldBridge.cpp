// Copyright (c) 2026 Sora Shigotaku. MIT License.
#include "PAWorldBridge.h"

#include "PAAutopilotController.h"
#include "PARuntime.h"
#include "Buildables/FGBuildable.h"
#include "Buildables/FGBuildableHubTerminal.h"
#include "Buildables/FGBuildableTradingPost.h"
#include "Engine/Engine.h"
#include "Engine/World.h"
#include "EngineUtils.h"
#include "Equipment/FGBuildGun.h"
#include "Equipment/FGBuildGunDismantle.h"
#include "FGBuildableSubsystem.h"
#include "AI/FGCreatureController.h"
#include "Creature/FGCreature.h"
#include "FGCharacterBase.h"
#include "FGCharacterPlayer.h"
#include "FGCreatureSubsystem.h"
#include "FGChatManager.h"
#include "FGConstructDisqualifier.h"
#include "FGDismantleInterface.h"
#include "FGGamePhase.h"
#include "FGGamePhaseManager.h"
#include "FGHealthComponent.h"
#include "FGPlayerController.h"
#include "FGAdminInterface.h"
#include "FGPlayerStartRespawnPoint.h"
#include "FGPlayerStartTradingPost.h"
#include "FGStartingPod.h"
#include "GameFramework/PlayerStart.h"
#include "FGInventoryComponent.h"
#include "Equipment/FGEquipment.h"
#include "Resources/FGEquipmentDescriptor.h"
#include "FGInventoryLibrary.h"
#include "FGInventoryComponentEquipment.h"
#include "FGItemPickup.h"
#include "FGOnboardingStep.h"
#include "FGRecipe.h"
#include "FGRecipeManager.h"
#include "FGResearchManager.h"
#include "FGResearchTree.h"
#include "FGSchematic.h"
#include "FGSchematicManager.h"
#include "FGTutorialIntroManager.h"
#include "FGUseableInterface.h"
#include "FGWorkBench.h"
#include "GameFramework/PlayerController.h"
#include "Hologram/FGHologram.h"
#include "InputCoreTypes.h"
#include "InputKeyEventArgs.h"
#include "ItemAmount.h"
#include "Resources/FGItemDescriptor.h"
#include "Resources/FGResourceNode.h"
#include "Serialization/JsonSerializer.h"
#include "Serialization/JsonWriter.h"

// Defined near EquipHand (GAM-36): inferred hand-holster state from public equipment API.
static bool PAHandHolstered(AFGCharacterPlayer* Pioneer);

namespace
{
	FString SerializeJson(const TSharedPtr<FJsonObject>& Obj)
	{
		FString Output;
		const TSharedRef<TJsonWriter<>> Writer = TJsonWriterFactory<>::Create(&Output);
		FJsonSerializer::Serialize(Obj.ToSharedRef(), Writer);
		return Output;
	}

	FString PurityToString(EResourcePurity Purity)
	{
		switch (Purity)
		{
		case EResourcePurity::RP_Inpure: return TEXT("impure");
		case EResourcePurity::RP_Pure: return TEXT("pure");
		default: return TEXT("normal");
		}
	}

	FString GetString(const TSharedPtr<FJsonObject>& Body, const TCHAR* Field, const FString& Fallback = FString())
	{
		FString Value;
		if (Body.IsValid() && Body->TryGetStringField(Field, Value))
		{
			return Value;
		}
		return Fallback;
	}

	double GetNumber(const TSharedPtr<FJsonObject>& Body, const TCHAR* Field, double Fallback)
	{
		double Value = Fallback;
		if (Body.IsValid() && Body->TryGetNumberField(Field, Value))
		{
			return Value;
		}
		return Fallback;
	}

	bool GetBool(const TSharedPtr<FJsonObject>& Body, const TCHAR* Field, bool Fallback)
	{
		bool Value = Fallback;
		if (Body.IsValid() && Body->TryGetBoolField(Field, Value))
		{
			return Value;
		}
		return Fallback;
	}

	FString StripSuffixC(const FString& In)
	{
		FString Out = In;
		Out.RemoveFromEnd(TEXT("_C"));
		return Out;
	}

	constexpr double CreatureNearbyRadiusCm = 12000.0; // 120 m
	constexpr int32 CreatureNearbyCap = 32;

	FString CreatureStateToString(ECreatureState State)
	{
		switch (State)
		{
		case ECreatureState::CS_Roam: return TEXT("Roam");
		case ECreatureState::CS_Alert: return TEXT("Alert");
		case ECreatureState::CS_Fight: return TEXT("Fight");
		case ECreatureState::CS_Flee: return TEXT("Flee");
		case ECreatureState::CS_Investigate: return TEXT("Investigate");
		default: return TEXT("Default");
		}
	}

	struct FPANearbyCreature
	{
		double Distance = 0.0;
		TSharedPtr<FJsonObject> Json;
	};

	// Read-only telemetry: enumerates every creature the game currently tracks via
	// AFGCreatureSubsystem::GetAllCreatures() (no hardcoded class list) and never touches creature AI/aggro.
	void AppendCreatureTelemetry(UWorld* World, AFGCharacterPlayer* Pioneer, const FVector& PioneerLoc, const TSharedPtr<FJsonObject>& Root)
	{
		TArray<FPANearbyCreature> Nearby;
		TMap<FString, int32> Roster;
		int32 TotalCreatures = 0;

		if (AFGCreatureSubsystem* CreatureSubsystem = AFGCreatureSubsystem::Get(World))
		{
			for (AFGCreature* Creature : CreatureSubsystem->GetAllCreatures())
			{
				if (!IsValid(Creature) || !Creature->GetClass())
				{
					continue;
				}
				++TotalCreatures;
				const FString ClassName = Creature->GetClass()->GetName();
				Roster.FindOrAdd(ClassName) += 1;

				if (!Pioneer)
				{
					continue;
				}
				const FVector Loc = Creature->GetActorLocation();
				const double Dist = FVector::Dist(PioneerLoc, Loc);
				if (Dist > CreatureNearbyRadiusCm)
				{
					continue;
				}

				TSharedPtr<FJsonObject> C = MakeShared<FJsonObject>();
				C->SetStringField(TEXT("id"), Creature->GetName());
				C->SetStringField(TEXT("class_name"), ClassName);
				TSharedPtr<FJsonObject> Pos = MakeShared<FJsonObject>();
				Pos->SetNumberField(TEXT("x"), Loc.X);
				Pos->SetNumberField(TEXT("y"), Loc.Y);
				Pos->SetNumberField(TEXT("z"), Loc.Z);
				C->SetObjectField(TEXT("position"), Pos);
				C->SetNumberField(TEXT("distance"), Dist);

				bool bDead = false;
				if (UFGHealthComponent* Health = Creature->GetHealthComponent())
				{
					bDead = Health->IsDead();
					C->SetNumberField(TEXT("health"), Health->GetCurrentHealth());
					C->SetNumberField(TEXT("max_health"), Health->GetMaxHealth());
				}
				else
				{
					C->SetField(TEXT("health"), MakeShared<FJsonValueNull>());
					C->SetField(TEXT("max_health"), MakeShared<FJsonValueNull>());
				}
				C->SetBoolField(TEXT("is_dead"), bDead);
				C->SetBoolField(TEXT("alive"), !bDead);
				C->SetStringField(TEXT("state"), CreatureStateToString(Creature->GetCurrentBehaviorState()));
				C->SetBoolField(TEXT("passive"), Creature->IsPassiveCreature());
				C->SetBoolField(TEXT("hostile"), !Creature->IsPassiveCreature());
				C->SetBoolField(TEXT("stunned"), Creature->IsStunned());

				AFGCreatureController* CreatureController = Creature->GetCreatureController();
				if (!CreatureController)
				{
					CreatureController = Cast<AFGCreatureController>(Creature->GetController());
				}
				if (CreatureController)
				{
					C->SetStringField(TEXT("controller_state"), CreatureStateToString(CreatureController->GetCurrentCreatureState()));
					C->SetBoolField(TEXT("targeting_pioneer"), CreatureController->GetCurrentTarget() == Pioneer);
					C->SetNumberField(TEXT("aggro"), CreatureController->GetAggroForTarget(Pioneer));
					C->SetBoolField(TEXT("visible"), CreatureController->IsTargetFullyVisible(Pioneer));
				}
				else
				{
					C->SetField(TEXT("controller_state"), MakeShared<FJsonValueNull>());
					C->SetBoolField(TEXT("targeting_pioneer"), false);
					C->SetNumberField(TEXT("aggro"), 0.0);
					C->SetBoolField(TEXT("visible"), false);
				}
				Nearby.Add({ Dist, C });
			}
		}

		Nearby.Sort([](const FPANearbyCreature& A, const FPANearbyCreature& B) { return A.Distance < B.Distance; });
		TArray<TSharedPtr<FJsonValue>> NearbyArr;
		for (int32 Index = 0; Index < Nearby.Num() && Index < CreatureNearbyCap; ++Index)
		{
			NearbyArr.Add(MakeShared<FJsonValueObject>(Nearby[Index].Json));
		}
		Root->SetArrayField(TEXT("nearby_creatures"), NearbyArr);
		Root->SetArrayField(TEXT("hostiles"), NearbyArr);
		Root->SetNumberField(TEXT("nearby_creatures_total"), Nearby.Num());

		Roster.KeySort([](const FString& A, const FString& B) { return A < B; });
		TSharedPtr<FJsonObject> RosterObj = MakeShared<FJsonObject>();
		for (const TPair<FString, int32>& Pair : Roster)
		{
			RosterObj->SetNumberField(Pair.Key, Pair.Value);
		}
		Root->SetObjectField(TEXT("creature_roster"), RosterObj);
		Root->SetNumberField(TEXT("creature_total"), TotalCreatures);
	}


	constexpr double NearbyRadiusCm = 30000.0; // 300 m
	constexpr double PhysicalMineRangeCm = 350.0;
	constexpr double PhysicalInteractRangeCm = 350.0;
	constexpr double PhysicalWorkBenchRangeCm = 400.0;
	constexpr double PhysicalHubRangeCm = 500.0;
	constexpr double PhysicalBuildGunRangeCm = 2500.0;
}

FPAResponse FPAResponse::Ok(const FString& Message, TSharedPtr<FJsonObject> Data)
{
	TSharedPtr<FJsonObject> Root = MakeShared<FJsonObject>();
	Root->SetBoolField(TEXT("ok"), true);
	Root->SetStringField(TEXT("message"), Message);
	Root->SetObjectField(TEXT("data"), Data.IsValid() ? Data : MakeShared<FJsonObject>());
	return { 200, SerializeJson(Root) };
}

FPAResponse FPAResponse::Error(int32 StatusCode, const FString& ErrorMessage)
{
	TSharedPtr<FJsonObject> Root = MakeShared<FJsonObject>();
	Root->SetBoolField(TEXT("ok"), false);
	Root->SetStringField(TEXT("error"), ErrorMessage);
	return { StatusCode, SerializeJson(Root) };
}

UWorld* FPAWorldBridge::GetGameWorld()
{
	if (!GEngine)
	{
		return nullptr;
	}
	for (const FWorldContext& Ctx : GEngine->GetWorldContexts())
	{
		if ((Ctx.WorldType == EWorldType::Game || Ctx.WorldType == EWorldType::PIE) && Ctx.World())
		{
			return Ctx.World();
		}
	}
	return nullptr;
}

AFGCharacterPlayer* FPAWorldBridge::GetPioneer(UWorld* World)
{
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

UFGWorkBench* FPAWorldBridge::FindNearestWorkBench(UWorld* World, const FVector& FromLoc, AActor*& OutActor, double& OutDist)
{
	OutActor = nullptr;
	OutDist = TNumericLimits<double>::Max();
	UFGWorkBench* BestBench = nullptr;
	if (!World)
	{
		return nullptr;
	}
	for (TActorIterator<AFGBuildable> It(World); It; ++It)
	{
		AFGBuildable* Buildable = *It;
		if (!Buildable)
		{
			continue;
		}
		if (UFGWorkBench* Bench = Buildable->FindComponentByClass<UFGWorkBench>())
		{
			const double Dist = FVector::Dist(FromLoc, Buildable->GetActorLocation());
			if (Dist < OutDist)
			{
				OutDist = Dist;
				OutActor = Buildable;
				BestBench = Bench;
			}
		}
	}
	return BestBench;
}

AFGBuildableTradingPost* FPAWorldBridge::FindPlacedHub(UWorld* World, const FVector& FromLoc, FVector& OutInteractLoc, double& OutDist)
{
	OutInteractLoc = FVector::ZeroVector;
	OutDist = TNumericLimits<double>::Max();
	AFGBuildableTradingPost* BestHub = nullptr;
	if (!World)
	{
		return nullptr;
	}
	for (TActorIterator<AFGBuildableTradingPost> It(World); It; ++It)
	{
		AFGBuildableTradingPost* Hub = *It;
		if (!Hub)
		{
			continue;
		}
		FVector CandidateLoc = Hub->GetActorLocation();
		double Dist = FVector::Dist(FromLoc, CandidateLoc);
		// Also measure against any Hub Terminal attached to this Trading Post
		for (TActorIterator<AFGBuildableHubTerminal> TermIt(World); TermIt; ++TermIt)
		{
			AFGBuildableHubTerminal* Term = *TermIt;
			if (Term && Term->GetTradingPost() == Hub)
			{
				const double TermDist = FVector::Dist(FromLoc, Term->GetActorLocation());
				if (TermDist < Dist)
				{
					Dist = TermDist;
					CandidateLoc = Term->GetActorLocation();
				}
			}
		}
		if (Dist < OutDist)
		{
			OutDist = Dist;
			OutInteractLoc = CandidateLoc;
			BestHub = Hub;
		}
	}
	return BestHub;
}

FString FPAWorldBridge::NormalizeClassName(const UClass* Class)
{
	if (!Class)
	{
		return FString();
	}
	FString Name = Class->GetName();
	Name.RemoveFromEnd(TEXT("_C"));
	return Name;
}

FString FPAWorldBridge::ItemShortName(TSubclassOf<UFGItemDescriptor> ItemClass)
{
	if (!ItemClass)
	{
		return TEXT("Unknown");
	}
	const FText Display = UFGItemDescriptor::GetItemName(ItemClass);
	if (!Display.IsEmpty())
	{
		return Display.ToString();
	}
	return NormalizeClassName(ItemClass.Get());
}

FString FPAWorldBridge::RecipeShortName(TSubclassOf<UFGRecipe> RecipeClass)
{
	if (!RecipeClass)
	{
		return TEXT("Unknown");
	}
	const FText Display = UFGRecipe::GetRecipeName(RecipeClass);
	if (!Display.IsEmpty())
	{
		return Display.ToString();
	}
	return NormalizeClassName(RecipeClass.Get());
}

FString FPAWorldBridge::SchematicShortName(TSubclassOf<UFGSchematic> SchematicClass)
{
	if (!SchematicClass)
	{
		return TEXT("Unknown");
	}
	const FText Display = UFGSchematic::GetSchematicDisplayName(SchematicClass);
	if (!Display.IsEmpty())
	{
		return Display.ToString();
	}
	return NormalizeClassName(SchematicClass.Get());
}

TSharedPtr<FJsonObject> FPAWorldBridge::MakeVectorJson(const FVector& Vec)
{
	TSharedPtr<FJsonObject> Obj = MakeShared<FJsonObject>();
	Obj->SetNumberField(TEXT("x"), Vec.X);
	Obj->SetNumberField(TEXT("y"), Vec.Y);
	Obj->SetNumberField(TEXT("z"), Vec.Z);
	return Obj;
}

bool FPAWorldBridge::ReadVectorJson(const TSharedPtr<FJsonObject>& Body, FVector& Out)
{
	if (!Body.IsValid())
	{
		return false;
	}
	double X = 0.0, Y = 0.0, Z = 0.0;
	if (Body->TryGetNumberField(TEXT("x"), X) && Body->TryGetNumberField(TEXT("y"), Y) && Body->TryGetNumberField(TEXT("z"), Z))
	{
		Out = FVector(X, Y, Z);
		return true;
	}
	const TSharedPtr<FJsonObject>* Sub = nullptr;
	if (Body->TryGetObjectField(TEXT("position"), Sub) && Sub && Sub->IsValid())
	{
		return ReadVectorJson(*Sub, Out);
	}
	return false;
}

TArray<TSharedPtr<FJsonValue>> FPAWorldBridge::ItemAmountsJson(const TArray<FItemAmount>& Items)
{
	TArray<TSharedPtr<FJsonValue>> Arr;
	for (const FItemAmount& Amt : Items)
	{
		TSharedPtr<FJsonObject> Obj = MakeShared<FJsonObject>();
		Obj->SetStringField(TEXT("item"), ItemShortName(Amt.ItemClass));
		Obj->SetStringField(TEXT("class"), NormalizeClassName(Amt.ItemClass.Get()));
		Obj->SetNumberField(TEXT("amount"), Amt.Amount);
		Arr.Add(MakeShared<FJsonValueObject>(Obj));
	}
	return Arr;
}

TSubclassOf<UFGRecipe> FPAWorldBridge::FindAvailableRecipe(UWorld* World, const FString& Name, bool bBuildRecipesOnly) const
{
	AFGRecipeManager* RecipeMgr = World ? AFGRecipeManager::Get(World) : nullptr;
	if (!RecipeMgr || Name.IsEmpty())
	{
		return nullptr;
	}
	const FString Needle = StripSuffixC(Name).TrimStartAndEnd();
	TArray<TSubclassOf<UFGRecipe>> Available = RecipeMgr->GetAllAvailableRecipes();
	TSubclassOf<UFGRecipe> PartialMatch = nullptr;

	for (TSubclassOf<UFGRecipe> Recipe : Available)
	{
		if (!Recipe)
		{
			continue;
		}
		if (bBuildRecipesOnly && !IsBuildRecipe(Recipe))
		{
			continue;
		}
		const FString ClassName = NormalizeClassName(Recipe.Get());
		const FString DisplayName = RecipeShortName(Recipe);
		if (ClassName.Equals(Needle, ESearchCase::IgnoreCase) || DisplayName.Equals(Needle, ESearchCase::IgnoreCase))
		{
			return Recipe;
		}
		if (!PartialMatch && (ClassName.Contains(Needle) || DisplayName.Contains(Needle)))
		{
			PartialMatch = Recipe;
		}
	}
	return PartialMatch;
}

TSubclassOf<UFGSchematic> FPAWorldBridge::FindSchematic(UWorld* World, const FString& Name) const
{
	AFGSchematicManager* Mgr = World ? AFGSchematicManager::Get(World) : nullptr;
	if (!Mgr || Name.IsEmpty())
	{
		return nullptr;
	}
	const FString Needle = StripSuffixC(Name).TrimStartAndEnd();
	TArray<TSubclassOf<UFGSchematic>> Schematics;
	Mgr->GetAvailableSchematicsOfTypes({ ESchematicType::EST_Milestone }, Schematics);
	TSubclassOf<UFGSchematic> Partial = nullptr;
	for (TSubclassOf<UFGSchematic> S : Schematics)
	{
		if (!S)
		{
			continue;
		}
		const FString ClassName = NormalizeClassName(S.Get());
		const FString DisplayName = SchematicShortName(S);
		if (ClassName.Equals(Needle, ESearchCase::IgnoreCase) || DisplayName.Equals(Needle, ESearchCase::IgnoreCase))
		{
			return S;
		}
		if (!Partial && (ClassName.Contains(Needle) || DisplayName.Contains(Needle)))
		{
			Partial = S;
		}
	}
	return Partial;
}

// ============================================================================
// GET /api/health
// ============================================================================
FPAResponse FPAWorldBridge::Health()
{
	UWorld* World = GetGameWorld();
	AFGCharacterPlayer* Pioneer = GetPioneer(World);
	TSharedPtr<FJsonObject> Data = MakeShared<FJsonObject>();
	Data->SetStringField(TEXT("mod"), TEXT("PioneerAutopilot"));
	Data->SetStringField(TEXT("version"), TEXT("2.1.0-physical"));
	Data->SetBoolField(TEXT("world_loaded"), World != nullptr);
	Data->SetBoolField(TEXT("pioneer_present"), Pioneer != nullptr);
	Data->SetBoolField(TEXT("autopilot_paused"), Runtime ? Runtime->bAutopilotPaused : false);
	Data->SetBoolField(TEXT("opportunistic_pickup"), Runtime ? Runtime->bOpportunisticPickup : true);
	return FPAResponse::Ok(TEXT("Pioneer Autopilot online"), Data);
}

// ============================================================================
// GET /api/state
// ============================================================================
FPAResponse FPAWorldBridge::BuildState(bool bPeekCommands)
{
	UWorld* World = GetGameWorld();
	if (!World)
	{
		return FPAResponse::Error(503, TEXT("No active game world loaded"));
	}
	APAAutopilotController* Controller = Runtime ? Runtime->GetController(World) : nullptr;
	AFGCharacterPlayer* Pioneer = GetPioneer(World);

	TSharedPtr<FJsonObject> Root = MakeShared<FJsonObject>();
	Root->SetBoolField(TEXT("ok"), true);
	Root->SetNumberField(TEXT("game_time_seconds"), World->GetTimeSeconds());
	Root->SetBoolField(TEXT("autopilot_paused"), Runtime ? Runtime->bAutopilotPaused : false);
	Root->SetStringField(TEXT("pause_reason"), Runtime ? Runtime->PauseReason : FString());
	Root->SetBoolField(TEXT("opportunistic_pickup"), Runtime ? Runtime->bOpportunisticPickup : true);

	if (Controller && Controller->GetLastPickup().bValid)
	{
		const FPALastPickupInfo& LP = Controller->GetLastPickup();
		TSharedPtr<FJsonObject> LPObj = MakeShared<FJsonObject>();
		LPObj->SetStringField(TEXT("item"), LP.Item);
		LPObj->SetStringField(TEXT("kind"), LP.Kind);
		LPObj->SetNumberField(TEXT("amount"), LP.Amount);
		LPObj->SetNumberField(TEXT("time"), LP.GameTime);
		LPObj->SetObjectField(TEXT("position"), MakeVectorJson(LP.Position));
		Root->SetObjectField(TEXT("last_pickup"), LPObj);
	}
	else
	{
		Root->SetField(TEXT("last_pickup"), MakeShared<FJsonValueNull>());
	}

	// Movement
	TSharedPtr<FJsonObject> MoveObj = MakeShared<FJsonObject>();
	MoveObj->SetStringField(TEXT("status"), Controller ? Controller->GetStatusString() : TEXT("idle"));
	MoveObj->SetBoolField(TEXT("has_target"), Controller ? Controller->HasMoveTarget() : false);
	if (Controller && Controller->HasMoveTarget())
	{
		MoveObj->SetObjectField(TEXT("target"), MakeVectorJson(Controller->GetMoveTarget()));
	}
	Root->SetObjectField(TEXT("movement"), MoveObj);

	// Physical action state fields
	Root->SetBoolField(TEXT("build_gun_equipped"), Pioneer ? Pioneer->IsBuildGunEquipped() : false);
	Root->SetBoolField(TEXT("is_mining"), Controller ? Controller->IsMining() : false);
	Root->SetStringField(TEXT("mining_node_id"), Controller ? Controller->GetMiningNodeId() : FString());

	FString OnboardingStepStr = TEXT("unknown");
	if (AFGTutorialIntroManager* IntroMgr = AFGTutorialIntroManager::Get(World))
	{
		if (IntroMgr->GetIsTutorialCompleted())
		{
			OnboardingStepStr = TEXT("completed");
		}
		else if (UFGOnboardingStep* Step = IntroMgr->GetCurrentOnboardingStep())
		{
			OnboardingStepStr = Step->GetName();
		}
		else
		{
			OnboardingStepStr = TEXT("intro");
		}
	}
	Root->SetStringField(TEXT("onboarding_step"), OnboardingStepStr);

	// Pioneer
	TSharedPtr<FJsonObject> PioneerObj = MakeShared<FJsonObject>();
	TArray<TSharedPtr<FJsonValue>> InvArr;
	const FVector PioneerLoc = Pioneer ? Pioneer->GetActorLocation() : FVector::ZeroVector;
	PioneerObj->SetBoolField(TEXT("present"), Pioneer != nullptr);
	PioneerObj->SetBoolField(TEXT("is_dead"), Pioneer == nullptr);
	PioneerObj->SetBoolField(TEXT("is_alive"), false);
	if (Pioneer)
	{
		PioneerObj->SetObjectField(TEXT("position"), MakeVectorJson(PioneerLoc));
		const FRotator Rot = Pioneer->GetControlRotation();
		TSharedPtr<FJsonObject> RotObj = MakeShared<FJsonObject>();
		RotObj->SetNumberField(TEXT("pitch"), Rot.Pitch);
		RotObj->SetNumberField(TEXT("yaw"), Rot.Yaw);
		RotObj->SetNumberField(TEXT("roll"), Rot.Roll);
		PioneerObj->SetObjectField(TEXT("rotation"), RotObj);
		if (UFGHealthComponent* Health = Pioneer->GetHealthComponent())
		{
			PioneerObj->SetNumberField(TEXT("health"), Health->GetCurrentHealth());
			PioneerObj->SetNumberField(TEXT("max_health"), Health->GetMaxHealth());
			const bool bPioneerDead = Health->IsDead();
			PioneerObj->SetBoolField(TEXT("is_dead"), bPioneerDead);
			PioneerObj->SetBoolField(TEXT("is_alive"), !bPioneerDead);
			}
			else
			{
				PioneerObj->SetBoolField(TEXT("is_dead"), false);
				PioneerObj->SetBoolField(TEXT("is_alive"), true);
			}
		if (UFGInventoryComponent* Inv = Pioneer->GetInventory())
		{
			TArray<FInventoryStack> Stacks;
			Inv->GetInventoryStacks(Stacks);
			for (const FInventoryStack& Stack : Stacks)
			{
				if (Stack.HasItems() && Stack.Item.GetItemClass())
				{
					TSharedPtr<FJsonObject> S = MakeShared<FJsonObject>();
					S->SetStringField(TEXT("item"), ItemShortName(Stack.Item.GetItemClass()));
					S->SetStringField(TEXT("class"), NormalizeClassName(Stack.Item.GetItemClass().Get()));
					S->SetNumberField(TEXT("amount"), Stack.NumItems);
					InvArr.Add(MakeShared<FJsonValueObject>(S));
				}
			}
		}
	}
	PioneerObj->SetArrayField(TEXT("inventory"), InvArr);
	// Hand slot readout (GAM-36): what the pioneer actually holds in ES_ARMS, so the agent can
	// verify a healing consumable is in hand before pressing Left Click.
	{
		FString ActiveName;
		FString ActiveClass;
		bool bHolstered = false;
		bool bHandKnown = false;
		TArray<TSharedPtr<FJsonValue>> ArmsArr;
		if (Pioneer)
		{
			bHandKnown = true;
			bHolstered = PAHandHolstered(Pioneer);
			if (Pioneer->IsBuildGunEquipped())
			{
				ActiveName = TEXT("Build Gun");
				ActiveClass = TEXT("BP_BuildGun");
			}
			else if (!bHolstered)
			{
				const FInventoryItem ActiveItem = Pioneer->GetActiveEquipmentItem(EEquipmentSlot::ES_ARMS);
				if (ActiveItem.GetItemClass())
				{
					ActiveName = ItemShortName(ActiveItem.GetItemClass());
					ActiveClass = NormalizeClassName(ActiveItem.GetItemClass().Get());
				}
			}
			if (UFGInventoryComponentEquipment* ArmsInv = Pioneer->GetEquipmentSlot(EEquipmentSlot::ES_ARMS))
			{
				const int32 ArmsSize = ArmsInv->GetSizeLinear();
				const int32 ActiveIdx = ArmsInv->GetActiveIndex();
				for (int32 Idx = 0; Idx < ArmsSize; ++Idx)
				{
					FInventoryStack Stack;
					if (ArmsInv->GetStackFromIndex(Idx, Stack) && Stack.HasItems() && Stack.Item.GetItemClass())
					{
						TSharedPtr<FJsonObject> A = MakeShared<FJsonObject>();
						A->SetNumberField(TEXT("index"), Idx);
						A->SetStringField(TEXT("item"), ItemShortName(Stack.Item.GetItemClass()));
						A->SetStringField(TEXT("class"), NormalizeClassName(Stack.Item.GetItemClass().Get()));
						A->SetNumberField(TEXT("amount"), Stack.NumItems);
						A->SetBoolField(TEXT("active"), Idx == ActiveIdx);
						ArmsArr.Add(MakeShared<FJsonValueObject>(A));
					}
				}
			}
		}
		PioneerObj->SetStringField(TEXT("active_equipment"), ActiveName);
		PioneerObj->SetStringField(TEXT("active_equipment_class"), ActiveClass);
		PioneerObj->SetStringField(TEXT("hand_item"), ActiveName);
		PioneerObj->SetBoolField(TEXT("hands_holstered"), bHolstered);
		PioneerObj->SetBoolField(TEXT("hand_slot_reported"), bHandKnown);
		PioneerObj->SetArrayField(TEXT("arms_equipment"), ArmsArr);
	}
	Root->SetObjectField(TEXT("pioneer"), PioneerObj);

	// Placed HUB & nearest Craft Bench
	FVector HubInteractLoc = FVector::ZeroVector;
	double HubDist = 0.0;
	AFGBuildableTradingPost* PlacedHub = FindPlacedHub(World, PioneerLoc, HubInteractLoc, HubDist);
	Root->SetBoolField(TEXT("has_hub"), PlacedHub != nullptr);
	if (PlacedHub)
	{
		Root->SetObjectField(TEXT("hub_position"), MakeVectorJson(HubInteractLoc));
	}
	else
	{
		Root->SetField(TEXT("hub_position"), MakeShared<FJsonValueNull>());
	}

	AActor* BenchActor = nullptr;
	double BenchDist = 0.0;
	UFGWorkBench* NearestBench = FindNearestWorkBench(World, PioneerLoc, BenchActor, BenchDist);
	if (NearestBench && BenchActor)
	{
		TSharedPtr<FJsonObject> BenchObj = MakeShared<FJsonObject>();
		BenchObj->SetStringField(TEXT("id"), BenchActor->GetName());
		BenchObj->SetObjectField(TEXT("position"), MakeVectorJson(BenchActor->GetActorLocation()));
		BenchObj->SetNumberField(TEXT("distance"), BenchDist);
		Root->SetObjectField(TEXT("nearest_workbench"), BenchObj);
	}
	else
	{
		Root->SetField(TEXT("nearest_workbench"), MakeShared<FJsonValueNull>());
	}

	// Nearby resource nodes
	TArray<TSharedPtr<FJsonValue>> NodesArr;
	for (TActorIterator<AFGResourceNode> It(World); It; ++It)
	{
		AFGResourceNode* Node = *It;
		if (!Node)
		{
			continue;
		}
		const double Dist = FVector::Dist(PioneerLoc, Node->GetActorLocation());
		if (Dist > NearbyRadiusCm)
		{
			continue;
		}
		TSharedPtr<FJsonObject> N = MakeShared<FJsonObject>();
		N->SetStringField(TEXT("id"), Node->GetName());
		N->SetStringField(TEXT("resource"), ItemShortName(Node->GetResourceClass()));
		N->SetStringField(TEXT("resource_class"), NormalizeClassName(Node->GetResourceClass().Get()));
		N->SetStringField(TEXT("purity"), PurityToString(Node->GetResourcePurity()));
		N->SetObjectField(TEXT("position"), MakeVectorJson(Node->GetActorLocation()));
		N->SetNumberField(TEXT("distance"), Dist);
		N->SetBoolField(TEXT("occupied"), Node->IsOccupied());
		NodesArr.Add(MakeShared<FJsonValueObject>(N));
	}
	NodesArr.Sort([](const TSharedPtr<FJsonValue>& A, const TSharedPtr<FJsonValue>& B)
	{
		return A->AsObject()->GetNumberField(TEXT("distance")) < B->AsObject()->GetNumberField(TEXT("distance"));
	});
	Root->SetArrayField(TEXT("resource_nodes"), NodesArr);

	// Nearby buildings
	TArray<TSharedPtr<FJsonValue>> BuildingsArr;
	for (TActorIterator<AFGBuildable> It(World); It; ++It)
	{
		AFGBuildable* B = *It;
		if (!B)
		{
			continue;
		}
		const double Dist = FVector::Dist(PioneerLoc, B->GetActorLocation());
		if (Dist > NearbyRadiusCm)
		{
			continue;
		}
		TSharedPtr<FJsonObject> Obj = MakeShared<FJsonObject>();
		Obj->SetStringField(TEXT("id"), B->GetName());
		Obj->SetStringField(TEXT("type"), NormalizeClassName(B->GetClass()));
		Obj->SetObjectField(TEXT("position"), MakeVectorJson(B->GetActorLocation()));
		Obj->SetNumberField(TEXT("yaw"), B->GetActorRotation().Yaw);
		Obj->SetNumberField(TEXT("distance"), Dist);
		BuildingsArr.Add(MakeShared<FJsonValueObject>(Obj));
	}
	Root->SetArrayField(TEXT("buildings"), BuildingsArr);

	// HUB milestones
	TSharedPtr<FJsonObject> HubObj = MakeShared<FJsonObject>();
	HubObj->SetBoolField(TEXT("placed"), PlacedHub != nullptr);
	if (AFGSchematicManager* Mgr = AFGSchematicManager::Get(World))
	{
		TSubclassOf<UFGSchematic> Active = Mgr->GetActiveSchematic();
		if (Active)
		{
			HubObj->SetStringField(TEXT("active_milestone"), SchematicShortName(Active));
			HubObj->SetStringField(TEXT("active_milestone_class"), NormalizeClassName(Active.Get()));
			HubObj->SetArrayField(TEXT("remaining_cost"), ItemAmountsJson(Mgr->GetRemainingCostFor(Active)));
			HubObj->SetBoolField(TEXT("paid_off"), Mgr->IsSchematicPaidOff(Active));
		}
		else
		{
			HubObj->SetField(TEXT("active_milestone"), MakeShared<FJsonValueNull>());
			HubObj->SetArrayField(TEXT("remaining_cost"), {});
		}
		TArray<TSubclassOf<UFGSchematic>> Available;
		Mgr->GetAvailableSchematicsOfTypes({ ESchematicType::EST_Milestone }, Available);
		TArray<TSharedPtr<FJsonValue>> AvailArr;
		for (TSubclassOf<UFGSchematic> S : Available)
		{
			if (!S)
			{
				continue;
			}
			TSharedPtr<FJsonObject> Obj = MakeShared<FJsonObject>();
			Obj->SetStringField(TEXT("name"), SchematicShortName(S));
			Obj->SetStringField(TEXT("class"), NormalizeClassName(S.Get()));
			Obj->SetNumberField(TEXT("tier"), UFGSchematic::GetTechTier(S));
			Obj->SetArrayField(TEXT("cost"), ItemAmountsJson(UFGSchematic::GetCost(S)));
			AvailArr.Add(MakeShared<FJsonValueObject>(Obj));
		}
		HubObj->SetArrayField(TEXT("available_milestones"), AvailArr);
	}
	Root->SetObjectField(TEXT("hub"), HubObj);

	// Space Elevator phase
	TSharedPtr<FJsonObject> PhaseObj = MakeShared<FJsonObject>();
	if (AFGGamePhaseManager* PhaseMgr = AFGGamePhaseManager::Get(World))
	{
		UFGGamePhase* Phase = PhaseMgr->GetCurrentGamePhase();
		const int32 Index = Phase ? PhaseMgr->GetGamePhaseIndexFromGamePhase(Phase) : -1;
		PhaseObj->SetNumberField(TEXT("phase_index"), Index);
		TArray<FRemainingPhaseCost> Remaining;
		PhaseMgr->GetRemainingPhaseCosts(Remaining);
		TArray<TSharedPtr<FJsonValue>> RemArr;
		for (const FRemainingPhaseCost& C : Remaining)
		{
			TSharedPtr<FJsonObject> Obj = MakeShared<FJsonObject>();
			Obj->SetStringField(TEXT("item"), ItemShortName(C.ItemClass));
			Obj->SetNumberField(TEXT("remaining"), C.RemainingCost);
			Obj->SetNumberField(TEXT("total"), C.TotalCost);
			RemArr.Add(MakeShared<FJsonValueObject>(Obj));
		}
		PhaseObj->SetArrayField(TEXT("remaining_cost"), RemArr);
	}
	Root->SetObjectField(TEXT("space_elevator"), PhaseObj);

	// MAM research
	TSharedPtr<FJsonObject> MamObj = MakeShared<FJsonObject>();
	if (AFGResearchManager* Research = AFGResearchManager::Get(World))
	{
		TSubclassOf<UFGSchematic> Ongoing = Research->GetResearchBeingConducted();
		if (Ongoing)
		{
			MamObj->SetStringField(TEXT("ongoing"), SchematicShortName(Ongoing));
			MamObj->SetNumberField(TEXT("time_left_seconds"), Research->GetOngoingResearchTimeLeft(Ongoing));
			MamObj->SetBoolField(TEXT("complete"), Research->IsResearchComplete(Ongoing));
		}
		else
		{
			MamObj->SetField(TEXT("ongoing"), MakeShared<FJsonValueNull>());
		}
		TArray<TSubclassOf<UFGSchematic>> Completed;
		Research->GetAllCompletedResearch(Completed);
		TArray<TSharedPtr<FJsonValue>> CompletedArr;
		for (TSubclassOf<UFGSchematic> S : Completed)
		{
			CompletedArr.Add(MakeShared<FJsonValueString>(SchematicShortName(S)));
		}
		MamObj->SetArrayField(TEXT("completed"), CompletedArr);
		TArray<TSubclassOf<UFGResearchTree>> Trees;
		Research->GetAllResearchTrees(Trees);
		MamObj->SetNumberField(TEXT("research_tree_count"), Trees.Num());
	}
	Root->SetObjectField(TEXT("mam"), MamObj);

	// Available recipes
	TArray<TSharedPtr<FJsonValue>> RecipeArr;
	if (AFGRecipeManager* RecipeMgr = AFGRecipeManager::Get(World))
	{
		for (TSubclassOf<UFGRecipe> R : RecipeMgr->GetAllAvailableRecipes())
		{
			if (R)
			{
				RecipeArr.Add(MakeShared<FJsonValueString>(NormalizeClassName(R.Get())));
			}
		}
	}
	Root->SetArrayField(TEXT("available_recipes"), RecipeArr);

	// Unread /ai commands
	TArray<TSharedPtr<FJsonValue>> CmdArr;
	if (Runtime)
	{
		const TArray<FPACommand> Pending = bPeekCommands ? Runtime->PeekCommands() : Runtime->DrainCommands();
		for (const FPACommand& Cmd : Pending)
		{
			TSharedPtr<FJsonObject> Obj = MakeShared<FJsonObject>();
			Obj->SetNumberField(TEXT("id"), Cmd.Id);
			Obj->SetStringField(TEXT("sender"), Cmd.Sender);
			Obj->SetStringField(TEXT("text"), Cmd.Text);
			CmdArr.Add(MakeShared<FJsonValueObject>(Obj));
		}
	}
	Root->SetArrayField(TEXT("commands"), CmdArr);
	// Shared collection target (synced with clickable Slate HUD overlay and Python planner)
	Root->SetObjectField(TEXT("collection_target"), MakeCollectionTargetJson(Runtime));

	// 16-ray horizontal chest-height obstacle clearance sweep (0.0 = clear at 450cm, 1.0 = blocked at 0cm)
	TArray<TSharedPtr<FJsonValue>> ObstacleRaysArr;
	if (APAAutopilotController* RayCtrl = Runtime ? Runtime->GetController(World) : nullptr)
	{
		TArray<float> Rays;
		RayCtrl->ComputeObstacleRays(Pioneer, Rays);
		for (float V : Rays)
		{
			ObstacleRaysArr.Add(MakeShared<FJsonValueNumber>(static_cast<double>(V)));
		}
	}
	Root->SetArrayField(TEXT("obstacle_rays"), ObstacleRaysArr);

	// Read-only dynamic creature enumeration (nearby_creatures / hostiles + creature_roster)
	AppendCreatureTelemetry(World, Pioneer, PioneerLoc, Root);


	return { 200, SerializeJson(Root) };
}

// ============================================================================
// POST /api/chat
// ============================================================================

// Hard cheat lock helpers: console-opener keys and cheat slash commands.
bool PAIsConsoleOpenerKey(const FString& RawName)
{
	const FString K = RawName.TrimStartAndEnd().ToLower();
	return K == TEXT("~") || K == TEXT("`") || K == TEXT("tilde") || K == TEXT("backquote")
		|| K == TEXT("grave") || K == TEXT("oem_3") || K == TEXT("vk_oem_3");
}

bool PAIsCheatSlashCommand(const FString& Text)
{
	static const TCHAR* const CheatCommands[] = {
		TEXT("/cheat"), TEXT("/give"), TEXT("/additem"), TEXT("/fly"), TEXT("/god"), TEXT("/nocost"),
		TEXT("/nopower"), TEXT("/teleport"), TEXT("/tp"), TEXT("/unlock"), TEXT("/console"), TEXT("/exec"),
	};
	TArray<FString> Words;
	Text.TrimStartAndEnd().ToLower().ParseIntoArrayWS(Words);
	if (Words.Num() > 0 && Words[0] == TEXT("/ai"))
	{
		Words.RemoveAt(0);
	}
	if (Words.Num() == 0)
	{
		return false;
	}
	for (const TCHAR* Cmd : CheatCommands)
	{
		if (Words[0] == Cmd)
		{
			return true;
		}
	}
	return false;
}

FPAResponse PACheatAccessDisabled(const FString& What)
{
	UE_LOG(LogTemp, Error, TEXT("[PioneerAutopilot] CHEAT_ACCESS_DISABLED: %s"), *What);
	return { 403, TEXT("{\"ok\":false,\"error\":\"CHEAT_ACCESS_DISABLED\",\"hard_error\":true}") };
}

FPAResponse FPAWorldBridge::PostChat(const TSharedPtr<FJsonObject>& Body)
{
	UWorld* World = GetGameWorld();
	AFGChatManager* ChatMgr = World ? AFGChatManager::Get(World) : nullptr;
	if (!ChatMgr)
	{
		return FPAResponse::Error(503, TEXT("Chat manager not ready"));
	}
	const FString Message = GetString(Body, TEXT("message"));
	if (Message.IsEmpty())
	{
		return FPAResponse::Error(400, TEXT("Missing non-empty 'message'"));
	}
	if (PAIsCheatSlashCommand(Message))
	{
		return PACheatAccessDisabled(FString::Printf(TEXT("blocked cheat chat command '%s'"), *Message));
	}
	FChatMessageStruct Msg;
	Msg.MessageType = EFGChatMessageType::CMT_CustomMessage;
	Msg.MessageSender = FText::FromString(GetString(Body, TEXT("sender"), TEXT("Autopilot")));
	Msg.MessageSenderColor = FLinearColor(0.98f, 0.58f, 0.28f, 1.0f);
	Msg.MessageText = FText::FromString(Message);
	ChatMgr->BroadcastChatMessage(Msg, nullptr);
	return FPAResponse::Ok(TEXT("Posted chat message"));
}

// ============================================================================
// POST /api/command
// ============================================================================
FPAResponse FPAWorldBridge::QueueCommand(const TSharedPtr<FJsonObject>& Body)
{
	const FString Text = GetString(Body, TEXT("command"), GetString(Body, TEXT("text")));
	if (!Runtime || Text.IsEmpty())
	{
		return FPAResponse::Error(400, TEXT("Missing non-empty 'command'"));
	}
	if (PAIsCheatSlashCommand(Text))
	{
		return PACheatAccessDisabled(FString::Printf(TEXT("blocked cheat command '%s'"), *Text));
	}
	FString Clean = Text.TrimStartAndEnd();
	if (Clean.StartsWith(TEXT("/ai"), ESearchCase::IgnoreCase))
	{
		Clean = Clean.Mid(3).TrimStartAndEnd();
	}
	Runtime->QueueCommand(GetString(Body, TEXT("sender"), TEXT("CLI")), Clean);
	return FPAResponse::Ok(TEXT("Command queued"));
}

// ============================================================================
// POST /api/autopilot
// ============================================================================
FPAResponse FPAWorldBridge::Autopilot(const TSharedPtr<FJsonObject>& Body)
{
	if (!Runtime)
	{
		return FPAResponse::Error(503, TEXT("Runtime not ready"));
	}
	UWorld* World = GetGameWorld();
	APAAutopilotController* Controller = Runtime->GetController(World);
	FString Action = GetString(Body, TEXT("action")).ToLower();
	if (Action.IsEmpty())
	{
		bool bPaused;
		if (Body.IsValid() && Body->TryGetBoolField(TEXT("paused"), bPaused))
		{
			Action = bPaused ? TEXT("pause") : TEXT("resume");
		}
	}
	if (Body.IsValid() && Body->HasField(TEXT("auto_pause_on_manual_input")))
	{
		Runtime->bAutoPauseOnManualInput = GetBool(Body, TEXT("auto_pause_on_manual_input"), true);
	}
	if (Body.IsValid() && Body->HasField(TEXT("opportunistic_pickup")))
	{
		Runtime->bOpportunisticPickup = GetBool(Body, TEXT("opportunistic_pickup"), true);
	}

	if (Action == TEXT("pause"))
	{
		if (Controller) { Controller->StopPhysicalMining(); }
		Runtime->SetPaused(true, TEXT("api"));
	}
	else if (Action == TEXT("resume"))
	{
		Runtime->SetPaused(false, TEXT("api"));
	}
	else if (Action == TEXT("stop") || Action == TEXT("cancel"))
	{
		if (Controller)
		{
			Controller->StopPhysicalMining();
			Controller->CancelMove(TEXT("api stop"));
		}
		if (Action == TEXT("stop"))
		{
			Runtime->SetPaused(true, TEXT("api stop"));
		}
	}
	else if (Action == TEXT("toggle"))
	{
		Runtime->SetPaused(!Runtime->bAutopilotPaused, TEXT("api toggle"));
	}
	else if (!Action.IsEmpty() && Action != TEXT("status"))
	{
		return FPAResponse::Error(400, TEXT("Unknown action; use pause, resume, stop, cancel, toggle or status"));
	}

	TSharedPtr<FJsonObject> Data = MakeShared<FJsonObject>();
	Data->SetBoolField(TEXT("autopilot_paused"), Runtime->bAutopilotPaused);
	Data->SetStringField(TEXT("pause_reason"), Runtime->PauseReason);
	Data->SetBoolField(TEXT("auto_pause_on_manual_input"), Runtime->bAutoPauseOnManualInput);
	Data->SetBoolField(TEXT("opportunistic_pickup"), Runtime->bOpportunisticPickup);
	Data->SetStringField(TEXT("movement"), Controller ? Controller->GetStatusString() : TEXT("idle"));
	return FPAResponse::Ok(TEXT("Autopilot state updated"), Data);
}

// ============================================================================
// POST /api/action/move (Grounded walking only — no teleporting)
// ============================================================================
FPAResponse FPAWorldBridge::Move(const TSharedPtr<FJsonObject>& Body)
{
	UWorld* World = GetGameWorld();
	AFGCharacterPlayer* Pioneer = GetPioneer(World);
	if (!World || !Pioneer || !Runtime)
	{
		return FPAResponse::Error(503, TEXT("Pioneer not available"));
	}
	if (Runtime->bAutopilotPaused)
	{
		return FPAResponse::Error(409, TEXT("Autopilot is paused"));
	}
	FVector Target;
	if (!ReadVectorJson(Body, Target))
	{
		const FString TargetId = GetString(Body, TEXT("target_id"));
		bool bFound = false;
		if (!TargetId.IsEmpty())
		{
			for (TActorIterator<AActor> It(World); It; ++It)
			{
				if (It->GetName().Equals(TargetId, ESearchCase::IgnoreCase))
				{
					Target = It->GetActorLocation();
					bFound = true;
					break;
				}
			}
		}
		if (!bFound)
		{
			return FPAResponse::Error(400, TEXT("Provide x, y, z (or target_id)"));
		}
	}
	APAAutopilotController* Controller = Runtime->GetController(World);
	if (!Controller)
	{
		return FPAResponse::Error(500, TEXT("Could not create autopilot controller"));
	}
	const float Radius = static_cast<float>(GetNumber(Body, TEXT("acceptance_radius"), 200.0));
	Controller->SetMoveTarget(Target, Radius);

	TSharedPtr<FJsonObject> Data = MakeShared<FJsonObject>();
	Data->SetObjectField(TEXT("target"), MakeVectorJson(Target));
	Data->SetNumberField(TEXT("distance"), FVector::Dist(Pioneer->GetActorLocation(), Target));
	Data->SetStringField(TEXT("movement"), Controller->GetStatusString());
	return FPAResponse::Ok(TEXT("Walking toward target"), Data);
}

// ============================================================================
// POST /api/physical/look
// ============================================================================
FPAResponse FPAWorldBridge::PhysicalLook(const TSharedPtr<FJsonObject>& Body)
{
	UWorld* World = GetGameWorld();
	AFGCharacterPlayer* Pioneer = GetPioneer(World);
	if (!World || !Pioneer || !Runtime)
	{
		return FPAResponse::Error(503, TEXT("Pioneer not available"));
	}
	FVector Target;
	if (!ReadVectorJson(Body, Target))
	{
		const FString TargetId = GetString(Body, TEXT("target_id"));
		bool bFound = false;
		if (!TargetId.IsEmpty())
		{
			for (TActorIterator<AActor> It(World); It; ++It)
			{
				if (It->GetName().Equals(TargetId, ESearchCase::IgnoreCase))
				{
					Target = It->GetActorLocation();
					bFound = true;
					break;
				}
			}
		}
		if (!bFound)
		{
			return FPAResponse::Error(400, TEXT("Provide x, y, z or target_id"));
		}
	}
	APAAutopilotController* Controller = Runtime->GetController(World);
	if (!Controller)
	{
		return FPAResponse::Error(500, TEXT("Could not create autopilot controller"));
	}
	const float Duration = static_cast<float>(GetNumber(Body, TEXT("duration"), 1.5));
	Controller->SetLookTarget(Target, Duration);

	TSharedPtr<FJsonObject> Data = MakeShared<FJsonObject>();
	Data->SetObjectField(TEXT("target"), MakeVectorJson(Target));
	Data->SetNumberField(TEXT("distance"), FVector::Dist(Pioneer->GetActorLocation(), Target));
	return FPAResponse::Ok(TEXT("Aiming camera toward target"), Data);
}

// ============================================================================
// POST /api/physical/mine (and /api/action/mine)
// ============================================================================
FPAResponse FPAWorldBridge::Mine(const TSharedPtr<FJsonObject>& Body)
{
	UWorld* World = GetGameWorld();
	AFGCharacterPlayer* Pioneer = GetPioneer(World);
	if (!World || !Pioneer)
	{
		return FPAResponse::Error(503, TEXT("Pioneer not available"));
	}
	if (Runtime && Runtime->bAutopilotPaused)
	{
		return FPAResponse::Error(409, TEXT("Autopilot is paused"));
	}
	const FString NodeId = GetString(Body, TEXT("node_id"));
	const FString Resource = GetString(Body, TEXT("resource"));
	const int32 Amount = FMath::Clamp(static_cast<int32>(GetNumber(Body, TEXT("amount"), GetNumber(Body, TEXT("count"), 1.0))), 1, 50);
	const float Duration = static_cast<float>(GetNumber(Body, TEXT("duration"), FMath::Max(3.0, Amount * 1.2)));

	AFGResourceNode* Best = nullptr;
	double BestDist = TNumericLimits<double>::Max();
	const FVector Loc = Pioneer->GetActorLocation();
	for (TActorIterator<AFGResourceNode> It(World); It; ++It)
	{
		AFGResourceNode* Node = *It;
		if (!Node)
		{
			continue;
		}
		if (!NodeId.IsEmpty() && !Node->GetName().Equals(NodeId, ESearchCase::IgnoreCase))
		{
			continue;
		}
		if (!Resource.IsEmpty() &&
			!ItemShortName(Node->GetResourceClass()).Contains(Resource) &&
			!NormalizeClassName(Node->GetResourceClass().Get()).Contains(Resource))
		{
			continue;
		}
		const double Dist = FVector::Dist(Loc, Node->GetActorLocation());
		if (Dist < BestDist)
		{
			BestDist = Dist;
			Best = Node;
		}
	}
	if (!Best)
	{
		return FPAResponse::Error(404, TEXT("No matching resource node found"));
	}

	TSharedPtr<FJsonObject> Data = MakeShared<FJsonObject>();
	Data->SetStringField(TEXT("node_id"), Best->GetName());
	Data->SetStringField(TEXT("resource"), ItemShortName(Best->GetResourceClass()));
	Data->SetObjectField(TEXT("position"), MakeVectorJson(Best->GetActorLocation()));
	Data->SetNumberField(TEXT("distance"), BestDist);

	if (BestDist > PhysicalMineRangeCm)
	{
		Data->SetBoolField(TEXT("needs_move"), true);
		return FPAResponse::Ok(TEXT("Node is out of physical mining reach (<= 350cm); walk closer first"), Data);
	}

	APAAutopilotController* Controller = Runtime ? Runtime->GetController(World) : nullptr;
	if (Controller)
	{
		Controller->StartPhysicalMining(Best, Amount, Duration);
	}

	Data->SetBoolField(TEXT("needs_move"), false);
	Data->SetBoolField(TEXT("mining"), true);
	Data->SetNumberField(TEXT("target_count"), Amount);
	return FPAResponse::Ok(FString::Printf(TEXT("Physically mining %s in-world"), *ItemShortName(Best->GetResourceClass())), Data);
}

// ============================================================================
// POST /api/physical/interact
// ============================================================================
FPAResponse FPAWorldBridge::PhysicalInteract(const TSharedPtr<FJsonObject>& Body)
{
	UWorld* World = GetGameWorld();
	AFGCharacterPlayer* Pioneer = GetPioneer(World);
	if (!World || !Pioneer)
	{
		return FPAResponse::Error(503, TEXT("Pioneer not available"));
	}
	if (Runtime && Runtime->bAutopilotPaused)
	{
		return FPAResponse::Error(409, TEXT("Autopilot is paused"));
	}

	const FString TargetId = GetString(Body, TEXT("target_id"));
	AActor* Best = nullptr;
	double BestDist = TNumericLimits<double>::Max();
	const FVector Loc = Pioneer->GetActorLocation();

	for (TActorIterator<AActor> It(World); It; ++It)
	{
		AActor* Actor = *It;
		if (!Actor || Actor == Pioneer || !Actor->Implements<UFGUseableInterface>())
		{
			continue;
		}
		if (!TargetId.IsEmpty() && !Actor->GetName().Equals(TargetId, ESearchCase::IgnoreCase))
		{
			continue;
		}
		const double Dist = FVector::Dist(Loc, Actor->GetActorLocation());
		if (Dist < BestDist)
		{
			BestDist = Dist;
			Best = Actor;
		}
	}
	if (!Best)
	{
		return FPAResponse::Error(404, TEXT("No matching useable actor found"));
	}

	TSharedPtr<FJsonObject> Data = MakeShared<FJsonObject>();
	Data->SetStringField(TEXT("target_id"), Best->GetName());
	Data->SetStringField(TEXT("class"), NormalizeClassName(Best->GetClass()));
	Data->SetObjectField(TEXT("position"), MakeVectorJson(Best->GetActorLocation()));
	Data->SetNumberField(TEXT("distance"), BestDist);

	if (BestDist > PhysicalInteractRangeCm)
	{
		Data->SetBoolField(TEXT("needs_move"), true);
		return FPAResponse::Ok(TEXT("Target is out of physical interaction reach (<= 350cm); walk closer first"), Data);
	}

	if (APAAutopilotController* Controller = Runtime ? Runtime->GetController(World) : nullptr)
	{
		Controller->SetLookTarget(Best->GetActorLocation(), 1.2f);
	}

	if (AFGItemPickup* Pickup = Cast<AFGItemPickup>(Best))
	{
		if (Pickup->IsPickedUp() || !Pickup->CanBePickedUp(Pioneer))
		{
			return FPAResponse::Error(409, TEXT("Item pickup cannot be collected right now"));
		}
		Pioneer->PickUpItem(Pickup);
		Data->SetBoolField(TEXT("needs_move"), false);
		return FPAResponse::Ok(FString::Printf(TEXT("Picked up %s"), *Best->GetName()), Data);
	}

	FUseState UseState;
	IFGUseableInterface::Execute_StartIsLookedAt(Best, Pioneer, UseState);
	IFGUseableInterface::Execute_OnUse(Best, Pioneer, UseState);
	IFGUseableInterface::Execute_OnUseStop(Best, Pioneer, UseState);
	IFGUseableInterface::Execute_StopIsLookedAt(Best, Pioneer, UseState);

	Data->SetBoolField(TEXT("needs_move"), false);
	return FPAResponse::Ok(FString::Printf(TEXT("Interacted with %s"), *Best->GetName()), Data);
}

// ============================================================================
// POST /api/physical/craft (and /api/action/craft) — Real UFGWorkBench only
// ============================================================================
FPAResponse FPAWorldBridge::Craft(const TSharedPtr<FJsonObject>& Body)
{
	UWorld* World = GetGameWorld();
	AFGCharacterPlayer* Pioneer = GetPioneer(World);
	UFGInventoryComponent* Inv = Pioneer ? Pioneer->GetInventory() : nullptr;
	if (!World || !Pioneer || !Inv)
	{
		return FPAResponse::Error(503, TEXT("Pioneer inventory not available"));
	}
	if (Runtime && Runtime->bAutopilotPaused)
	{
		return FPAResponse::Error(409, TEXT("Autopilot is paused"));
	}

	AActor* BenchActor = nullptr;
	double BenchDist = 0.0;
	UFGWorkBench* Bench = FindNearestWorkBench(World, Pioneer->GetActorLocation(), BenchActor, BenchDist);
	if (!Bench || !BenchActor)
	{
		return FPAResponse::Error(409, TEXT("No Craft Bench placed yet"));
	}

	if (BenchDist > PhysicalWorkBenchRangeCm)
	{
		TSharedPtr<FJsonObject> Data = MakeShared<FJsonObject>();
		Data->SetBoolField(TEXT("needs_move"), true);
		TSharedPtr<FJsonObject> BenchObj = MakeShared<FJsonObject>();
		BenchObj->SetStringField(TEXT("id"), BenchActor->GetName());
		BenchObj->SetObjectField(TEXT("position"), MakeVectorJson(BenchActor->GetActorLocation()));
		BenchObj->SetNumberField(TEXT("distance"), BenchDist);
		Data->SetObjectField(TEXT("nearest_workbench"), BenchObj);
		Data->SetObjectField(TEXT("position"), MakeVectorJson(BenchActor->GetActorLocation()));
		Data->SetNumberField(TEXT("distance"), BenchDist);
		return FPAResponse::Ok(TEXT("Craft Bench is out of reach (<= 400cm); walk to it first"), Data);
	}

	const FString RecipeName = GetString(Body, TEXT("recipe"));
	const int32 Count = FMath::Clamp(static_cast<int32>(GetNumber(Body, TEXT("count"), 1.0)), 1, 50);
	TSubclassOf<UFGRecipe> Recipe = FindAvailableRecipe(World, RecipeName, false);
	if (!Recipe)
	{
		return FPAResponse::Error(404, FString::Printf(TEXT("Recipe not available: %s"), *RecipeName));
	}
	if (IsBuildRecipe(Recipe))
	{
		return FPAResponse::Error(400, TEXT("That is a building recipe; use /api/physical/build"));
	}

	if (APAAutopilotController* Controller = Runtime ? Runtime->GetController(World) : nullptr)
	{
		Controller->SetLookTarget(BenchActor->GetActorLocation(), 1.5f);
	}

	Bench->SetWorkBenchUser(Pioneer);
	Bench->SetInventory(Inv);
	Bench->SetRecipe(Recipe);

	if (!Bench->CanProduce(Recipe, Inv))
	{
		Bench->SetWorkBenchUser(nullptr);
		return FPAResponse::Error(409, FString::Printf(TEXT("Cannot craft %s at workbench (missing ingredients or inventory full)"), *RecipeShortName(Recipe)));
	}

	int32 CraftedCount = 0;
	for (int32 i = 0; i < Count; ++i)
	{
		if (!Bench->CanProduce(Recipe, Inv))
		{
			break;
		}
		Bench->RemoveIngredientsAndAwardRewards(Inv, Recipe);
		Bench->CraftComplete();
		++CraftedCount;
	}
	Bench->SetWorkBenchUser(nullptr);

	TArray<TSharedPtr<FJsonValue>> Produced;
	for (const FItemAmount& Prod : UFGRecipe::GetProducts(Recipe))
	{
		TSharedPtr<FJsonObject> Obj = MakeShared<FJsonObject>();
		Obj->SetStringField(TEXT("item"), ItemShortName(Prod.ItemClass));
		Obj->SetNumberField(TEXT("amount"), Prod.Amount * CraftedCount);
		Produced.Add(MakeShared<FJsonValueObject>(Obj));
	}

	TSharedPtr<FJsonObject> Data = MakeShared<FJsonObject>();
	Data->SetBoolField(TEXT("needs_move"), false);
	Data->SetStringField(TEXT("workbench_id"), BenchActor->GetName());
	Data->SetStringField(TEXT("recipe"), NormalizeClassName(Recipe.Get()));
	Data->SetNumberField(TEXT("crafted"), CraftedCount);
	Data->SetArrayField(TEXT("produced"), Produced);
	return FPAResponse::Ok(FString::Printf(TEXT("Crafted %dx %s at workbench"), CraftedCount, *RecipeShortName(Recipe)), Data);
}

// ============================================================================
// POST /api/action/build — delegates to physical Build Gun BuildPlace
// ============================================================================
FPAResponse FPAWorldBridge::Build(const TSharedPtr<FJsonObject>& Body)
{
	return BuildPlace(Body);
}

// ============================================================================
// POST /api/physical/dismantle (and /api/action/dismantle) — Real Build Gun
// ============================================================================
FPAResponse FPAWorldBridge::Dismantle(const TSharedPtr<FJsonObject>& Body)
{
	UWorld* World = GetGameWorld();
	AFGCharacterPlayer* Pioneer = GetPioneer(World);
	UFGInventoryComponent* Inv = Pioneer ? Pioneer->GetInventory() : nullptr;
	if (!World || !Pioneer || !Inv)
	{
		return FPAResponse::Error(503, TEXT("Pioneer not available"));
	}
	if (Runtime && Runtime->bAutopilotPaused)
	{
		return FPAResponse::Error(409, TEXT("Autopilot is paused"));
	}

	const FString TargetId = GetString(Body, TEXT("building_id"));
	const FString TargetType = GetString(Body, TEXT("type"));
	AFGBuildable* Best = nullptr;
	double BestDist = TNumericLimits<double>::Max();
	const FVector Loc = Pioneer->GetActorLocation();

	for (TActorIterator<AFGBuildable> It(World); It; ++It)
	{
		AFGBuildable* B = *It;
		if (!B)
		{
			continue;
		}
		if (!TargetId.IsEmpty() && !B->GetName().Equals(TargetId, ESearchCase::IgnoreCase))
		{
			continue;
		}
		if (!TargetType.IsEmpty() && !NormalizeClassName(B->GetClass()).Contains(TargetType))
		{
			continue;
		}
		const double Dist = FVector::Dist(Loc, B->GetActorLocation());
		if (Dist < BestDist)
		{
			BestDist = Dist;
			Best = B;
		}
	}
	if (!Best)
	{
		return FPAResponse::Error(404, TEXT("No matching building found"));
	}

	if (BestDist > PhysicalBuildGunRangeCm)
	{
		TSharedPtr<FJsonObject> Data = MakeShared<FJsonObject>();
		Data->SetBoolField(TEXT("needs_move"), true);
		Data->SetStringField(TEXT("building_id"), Best->GetName());
		Data->SetObjectField(TEXT("position"), MakeVectorJson(Best->GetActorLocation()));
		Data->SetNumberField(TEXT("distance"), BestDist);
		return FPAResponse::Ok(TEXT("Building is out of Build Gun reach (<= 2500cm); walk closer first"), Data);
	}

	if (APAAutopilotController* Controller = Runtime ? Runtime->GetController(World) : nullptr)
	{
		Controller->SetLookTarget(Best->GetActorLocation(), 1.5f);
	}

	AFGBuildGun* BuildGun = Pioneer->GetBuildGun();
	if (!BuildGun)
	{
		return FPAResponse::Error(503, TEXT("Build Gun not available"));
	}
	if (!Pioneer->IsBuildGunEquipped())
	{
		Pioneer->ToggleBuildGun();
	}
	BuildGun->GotoDismantleState();

	if (!IFGDismantleInterface::Execute_CanDismantle(Best))
	{
		return FPAResponse::Error(409, TEXT("Target building cannot be dismantled"));
	}

	const FString RemovedName = Best->GetName();
	const FString RemovedClass = NormalizeClassName(Best->GetClass());
	TArray<FInventoryStack> Refunds;
	const bool bNoCost = IsNoCostMode(World);
	IFGDismantleInterface::Execute_GetDismantleRefund(Best, Refunds, bNoCost);
	IFGDismantleInterface::Execute_Dismantle(Best);
	if (!bNoCost)
	{
		for (const FInventoryStack& Stack : Refunds)
		{
			if (Stack.HasItems())
			{
				Inv->AddStack(Stack, true);
			}
		}
	}

	TSharedPtr<FJsonObject> Data = MakeShared<FJsonObject>();
	Data->SetBoolField(TEXT("needs_move"), false);
	Data->SetStringField(TEXT("id"), RemovedName);
	Data->SetStringField(TEXT("type"), RemovedClass);
	return FPAResponse::Ok(FString::Printf(TEXT("Dismantled %s with Build Gun"), *RemovedClass), Data);
}

// ============================================================================
// POST /api/physical/hub (and /api/action/milestone) — Requires placed HUB <= 500cm
// ============================================================================
FPAResponse FPAWorldBridge::Milestone(const TSharedPtr<FJsonObject>& Body)
{
	UWorld* World = GetGameWorld();
	AFGCharacterPlayer* Pioneer = GetPioneer(World);
	UFGInventoryComponent* Inv = Pioneer ? Pioneer->GetInventory() : nullptr;
	AFGSchematicManager* Mgr = World ? AFGSchematicManager::Get(World) : nullptr;
	if (!World || !Pioneer || !Inv || !Mgr)
	{
		return FPAResponse::Error(503, TEXT("Milestone manager not available"));
	}
	if (Runtime && Runtime->bAutopilotPaused)
	{
		return FPAResponse::Error(409, TEXT("Autopilot is paused"));
	}

	FVector HubInteractLoc = FVector::ZeroVector;
	double HubDist = 0.0;
	AFGBuildableTradingPost* Hub = FindPlacedHub(World, Pioneer->GetActorLocation(), HubInteractLoc, HubDist);
	if (!Hub)
	{
		return FPAResponse::Error(409, TEXT("HUB is not placed yet"));
	}
	if (HubDist > PhysicalHubRangeCm)
	{
		TSharedPtr<FJsonObject> Data = MakeShared<FJsonObject>();
		Data->SetBoolField(TEXT("needs_move"), true);
		Data->SetObjectField(TEXT("hub_position"), MakeVectorJson(HubInteractLoc));
		Data->SetObjectField(TEXT("position"), MakeVectorJson(HubInteractLoc));
		Data->SetNumberField(TEXT("distance"), HubDist);
		return FPAResponse::Ok(TEXT("HUB is out of reach (<= 500cm); walk to the HUB first"), Data);
	}

	if (APAAutopilotController* Controller = Runtime ? Runtime->GetController(World) : nullptr)
	{
		Controller->SetLookTarget(HubInteractLoc, 1.5f);
	}

	const FString Action = GetString(Body, TEXT("action"), TEXT("pay")).ToLower();
	if (Action == TEXT("select"))
	{
		const FString Name = GetString(Body, TEXT("name"));
		TSubclassOf<UFGSchematic> Schematic = FindSchematic(World, Name);
		if (!Schematic)
		{
			return FPAResponse::Error(404, FString::Printf(TEXT("Milestone not available: %s"), *Name));
		}
		if (!Mgr->SetActiveSchematic(Schematic))
		{
			return FPAResponse::Error(409, TEXT("Could not select that milestone"));
		}
		return FPAResponse::Ok(FString::Printf(TEXT("Selected milestone %s at HUB"), *SchematicShortName(Schematic)));
	}

	TSubclassOf<UFGSchematic> Active = Mgr->GetActiveSchematic();
	if (!Active)
	{
		return FPAResponse::Error(409, TEXT("No active milestone selected"));
	}

	if (Action == TEXT("pay"))
	{
		TArray<FItemAmount> ToPay;
		for (const FItemAmount& Remaining : Mgr->GetRemainingCostFor(Active))
		{
			const int32 Have = Inv->GetNumItems(Remaining.ItemClass);
			const int32 Pay = FMath::Min(Have, Remaining.Amount);
			if (Pay > 0)
			{
				ToPay.Add(FItemAmount(Remaining.ItemClass, Pay));
			}
		}
		if (ToPay.Num() == 0)
		{
			return FPAResponse::Error(409, TEXT("No items for the active milestone are in the inventory"));
		}
		TArray<FItemAmount> PayCopy = ToPay;
		Mgr->PayOffOnSchematic(Active, PayCopy);
		for (const FItemAmount& Paid : ToPay)
		{
			Inv->Remove(Paid.ItemClass, Paid.Amount);
		}
		TSharedPtr<FJsonObject> Data = MakeShared<FJsonObject>();
		Data->SetBoolField(TEXT("needs_move"), false);
		Data->SetArrayField(TEXT("paid"), ItemAmountsJson(ToPay));
		Data->SetArrayField(TEXT("remaining_cost"), ItemAmountsJson(Mgr->GetRemainingCostFor(Active)));
		Data->SetBoolField(TEXT("paid_off"), Mgr->IsSchematicPaidOff(Active));
		return FPAResponse::Ok(FString::Printf(TEXT("Paid items into %s at HUB"), *SchematicShortName(Active)), Data);
	}

	if (Action == TEXT("launch"))
	{
		if (!Mgr->IsSchematicPaidOff(Active))
		{
			return FPAResponse::Error(409, TEXT("Active milestone is not fully paid off"));
		}
		const FString Name = SchematicShortName(Active);
		Mgr->LaunchShip(Pioneer);
		return FPAResponse::Ok(FString::Printf(TEXT("Launched milestone %s from HUB"), *Name));
	}

	return FPAResponse::Error(400, TEXT("Unknown HUB action; use select, pay or launch"));
}

// ============================================================================
// Collection Target & Native InputKey endpoints
// ============================================================================
TSharedPtr<FJsonObject> FPAWorldBridge::MakeCollectionTargetJson(const UPARuntime* RT)
{
	TSharedPtr<FJsonObject> Obj = MakeShared<FJsonObject>();
	if (RT)
	{
		Obj->SetStringField(TEXT("resource"), RT->CollectionTarget.Resource);
		Obj->SetNumberField(TEXT("collected"), RT->CollectionTarget.Collected);
		Obj->SetNumberField(TEXT("target"), RT->CollectionTarget.Target);
		Obj->SetBoolField(TEXT("user_override"), RT->CollectionTarget.bUserOverride);
		Obj->SetNumberField(TEXT("revision"), RT->CollectionTarget.Revision);
	}
	else
	{
		Obj->SetStringField(TEXT("resource"), TEXT("Iron Ore"));
		Obj->SetNumberField(TEXT("collected"), 0);
		Obj->SetNumberField(TEXT("target"), 200);
		Obj->SetBoolField(TEXT("user_override"), false);
		Obj->SetNumberField(TEXT("revision"), 0);
	}
	return Obj;
}

FPAResponse FPAWorldBridge::GetCollectionTarget()
{
	TSharedPtr<FJsonObject> Obj = MakeCollectionTargetJson(Runtime);
	Obj->SetBoolField(TEXT("ok"), true);
	return { 200, SerializeJson(Obj) };
}

FPAResponse FPAWorldBridge::PostCollectionTarget(const TSharedPtr<FJsonObject>& Body)
{
	if (!Runtime)
	{
		return FPAResponse::Error(503, TEXT("Runtime not ready"));
	}
	if (Body.IsValid())
	{
		FString ResourceStr;
		if (Body->TryGetStringField(TEXT("resource"), ResourceStr) && !ResourceStr.TrimStartAndEnd().IsEmpty())
		{
			Runtime->CollectionTarget.Resource = ResourceStr.TrimStartAndEnd();
		}
		double CollectedVal = 0.0;
		if (Body->TryGetNumberField(TEXT("collected"), CollectedVal))
		{
			Runtime->CollectionTarget.Collected = FMath::Max(0, FMath::RoundToInt(CollectedVal));
		}

		bool bHasExplicitOverride = false;
		bool bOverrideVal = false;
		if (Body->TryGetBoolField(TEXT("user_override"), bOverrideVal))
		{
			bHasExplicitOverride = true;
		}

		double TargetVal = 0.0;
		const bool bHasTarget = Body->TryGetNumberField(TEXT("target"), TargetVal);

		if (bHasExplicitOverride && bOverrideVal)
		{
			// Explicit user override: always apply target and bump revision
			if (bHasTarget)
			{
				Runtime->CollectionTarget.Target = FMath::Clamp(FMath::RoundToInt(TargetVal), 1, 10000);
			}
			Runtime->CollectionTarget.bUserOverride = true;
			Runtime->CollectionTarget.Revision++;
		}
		else if (bHasExplicitOverride && !bOverrideVal)
		{
			// Explicit sync/clear from Python
			Runtime->CollectionTarget.bUserOverride = false;
			if (bHasTarget)
			{
				Runtime->CollectionTarget.Target = FMath::Clamp(FMath::RoundToInt(TargetVal), 1, 10000);
			}
		}
		else if (bHasTarget && !Runtime->CollectionTarget.bUserOverride)
		{
			// Routine Python status push: do NOT clobber an active HUD user override
			Runtime->CollectionTarget.Target = FMath::Clamp(FMath::RoundToInt(TargetVal), 1, 10000);
		}
	}
	return GetCollectionTarget();
}

namespace
{
	FKey ResolveInputKeyName(const FString& RawName)
	{
		const FString Name = RawName.TrimStartAndEnd();
		if (Name == TEXT("0")) return EKeys::Zero;
		if (Name == TEXT("1")) return EKeys::One;
		if (Name == TEXT("2")) return EKeys::Two;
		if (Name == TEXT("3")) return EKeys::Three;
		if (Name == TEXT("4")) return EKeys::Four;
		if (Name == TEXT("5")) return EKeys::Five;
		if (Name == TEXT("6")) return EKeys::Six;
		if (Name == TEXT("7")) return EKeys::Seven;
		if (Name == TEXT("8")) return EKeys::Eight;
		if (Name == TEXT("9")) return EKeys::Nine;
		if (Name.Equals(TEXT("Space"), ESearchCase::IgnoreCase)) return EKeys::SpaceBar;
		if (Name.Equals(TEXT("Shift"), ESearchCase::IgnoreCase)) return EKeys::LeftShift;
		if (Name.Equals(TEXT("Esc"), ESearchCase::IgnoreCase)) return EKeys::Escape;
		return FKey(*Name);
	}
}

FPAResponse FPAWorldBridge::InputKey(const TSharedPtr<FJsonObject>& Body)
{
	UWorld* World = GetGameWorld();
	AFGCharacterPlayer* Pioneer = GetPioneer(World);
	APlayerController* PC = Pioneer ? Cast<APlayerController>(Pioneer->GetController()) : nullptr;
	if (!PC)
	{
		return FPAResponse::Error(503, TEXT("Local PlayerController not ready"));
	}

	const FString KeyName = GetString(Body, TEXT("key"));
	if (KeyName.IsEmpty())
	{
		return FPAResponse::Error(400, TEXT("Missing 'key' field"));
	}
	if (PAIsConsoleOpenerKey(KeyName))
	{
		return PACheatAccessDisabled(FString::Printf(TEXT("blocked console-opener key '%s'"), *KeyName));
	}
	const FKey Key = ResolveInputKeyName(KeyName);
	if (!Key.IsValid())
	{
		return FPAResponse::Error(400, FString::Printf(TEXT("Unknown key: %s"), *KeyName));
	}

	const FString Action = GetString(Body, TEXT("action"), TEXT("tap")).ToLower();
	const int32 HoldMs = FMath::Clamp(FMath::RoundToInt(GetNumber(Body, TEXT("hold_ms"), 150.0)), 10, 5000);

	if (Action == TEXT("press"))
	{
		PC->InputKey(FInputKeyEventArgs::CreateSimulated(Key, IE_Pressed, 1.0f));
	}
	else if (Action == TEXT("release"))
	{
		PC->InputKey(FInputKeyEventArgs::CreateSimulated(Key, IE_Released, 0.0f));
	}
	else if (Action == TEXT("tap"))
	{
		PC->InputKey(FInputKeyEventArgs::CreateSimulated(Key, IE_Pressed, 1.0f));
		if (APAAutopilotController* Ctrl = Runtime ? Runtime->GetController(World) : nullptr)
		{
			Ctrl->QueueKeyRelease(Key, static_cast<float>(HoldMs) / 1000.0f);
		}
		else
		{
			PC->InputKey(FInputKeyEventArgs::CreateSimulated(Key, IE_Released, 0.0f));
		}
	}
	else
	{
		return FPAResponse::Error(400, TEXT("Unknown action; use tap, press, or release"));
	}

	TSharedPtr<FJsonObject> Out = MakeShared<FJsonObject>();
	Out->SetBoolField(TEXT("ok"), true);
	Out->SetStringField(TEXT("key"), Key.GetFName().ToString());
	Out->SetStringField(TEXT("action"), Action);
	Out->SetNumberField(TEXT("hold_ms"), HoldMs);
	return { 200, SerializeJson(Out) };
}

// ============================================================================
// POST /api/respawn
// Triggers Satisfactory's own legitimate respawn flow for the local pioneer:
// AFGPlayerController::StartRespawn() (the same entry the death-screen Respawn
// input uses), which runs Server_Respawn -> AFGGameMode::RestartPlayer ->
// ChoosePlayerStart. Body: {"force": true} optionally suicides a living pioneer
// first (lethal-hazard stuck recovery) before respawning.
// Spawn point: chosen by the game, priority placed respawn point > HUB (Trading
// Post) player starts > starting-point player starts > fallback. No public SML
// API lets a mod pick the spawn, so before the HUB exists the game may use one of
// the starting-area player starts (which can be away from the Drop Pod).
// ============================================================================
FPAResponse FPAWorldBridge::Respawn(const TSharedPtr<FJsonObject>& Body)
{
	auto MakeBody = [](bool bOk, TSharedPtr<FJsonObject> Obj, int32 Code) -> FPAResponse
	{
		Obj->SetBoolField(TEXT("ok"), bOk);
		return { Code, SerializeJson(Obj) };
	};
	auto Fail = [&](int32 Code, const FString& Reason, bool bWasDead) -> FPAResponse
	{
		TSharedPtr<FJsonObject> Obj = MakeShared<FJsonObject>();
		Obj->SetBoolField(TEXT("was_dead"), bWasDead);
		Obj->SetBoolField(TEXT("triggered"), false);
		Obj->SetStringField(TEXT("reason"), Reason);
		return MakeBody(false, Obj, Code);
	};

	bool bForce = false;
	if (Body.IsValid())
	{
		Body->TryGetBoolField(TEXT("force"), bForce);
	}

	UWorld* World = GetGameWorld();
	if (!World)
	{
		return Fail(503, TEXT("world_not_loaded"), false);
	}

	// Find the local player controller directly: when the pioneer is dead the pawn
	// may be gone, so GetPioneer() alone is not enough.
	AFGPlayerController* PC = nullptr;
	for (FConstPlayerControllerIterator It = World->GetPlayerControllerIterator(); It; ++It)
	{
		APlayerController* Candidate = It->Get();
		if (Candidate && Candidate->IsLocalController())
		{
			PC = Cast<AFGPlayerController>(Candidate);
			if (PC)
			{
				break;
			}
		}
	}
	if (!PC)
	{
		return Fail(503, TEXT("local_player_controller_not_ready"), false);
	}

	AFGCharacterPlayer* Pioneer = Cast<AFGCharacterPlayer>(PC->GetPawn());
	bool bHealthDead = false;
	double HealthNow = -1.0;
	if (Pioneer)
	{
		if (UFGHealthComponent* Health = Pioneer->GetHealthComponent())
		{
			bHealthDead = Health->IsDead() || Health->GetCurrentHealth() <= 0.0f;
			HealthNow = Health->GetCurrentHealth();
		}
	}
	const bool bNeedRespawn = PC->NeedRespawn();
	const bool bWasDead = bHealthDead || bNeedRespawn || Pioneer == nullptr;

	if (PC->IsRespawning())
	{
		return Fail(409, TEXT("already_respawning"), bWasDead);
	}

	bool bForcedSuicide = false;
	if (!bWasDead)
	{
		if (!bForce)
		{
			return Fail(409, TEXT("pioneer_not_dead"), false);
		}
		PC->Suicide();
		bForcedSuicide = true;
	}

	PC->StartRespawn();

	// Report which kind of spawn point Satisfactory will pick from (read-only).
	bool bHasRespawnPoint = false;
	bool bHasHubStart = false;
	int32 StartingPointStarts = 0;
	for (TActorIterator<APlayerStart> It(World); It; ++It)
	{
		APlayerStart* Start = *It;
		if (!Start)
		{
			continue;
		}
		if (Start->IsA<AFGPlayerStartRespawnPoint>())
		{
			bHasRespawnPoint = true;
		}
		else if (Start->IsA<AFGPlayerStartTradingPost>())
		{
			bHasHubStart = true;
		}
		else
		{
			++StartingPointStarts;
		}
	}
	FVector HubInteract;
	double HubDist = 0.0;
	const bool bHubPlaced = FindPlacedHub(World, FVector::ZeroVector, HubInteract, HubDist) != nullptr;
	AFGStartingPod* StartingPod = nullptr;
	for (TActorIterator<AFGStartingPod> It(World); It; ++It)
	{
		if (*It)
		{
			StartingPod = *It;
			break;
		}
	}

	FString Expected;
	if (bHasRespawnPoint)
	{
		Expected = TEXT("placed_respawn_point");
	}
	else if (bHasHubStart || bHubPlaced)
	{
		Expected = TEXT("hub");
	}
	else if (StartingPointStarts > 0)
	{
		Expected = TEXT("starting_point_player_start");
	}
	else
	{
		Expected = TEXT("fallback");
	}

	TSharedPtr<FJsonObject> Obj = MakeShared<FJsonObject>();
	Obj->SetBoolField(TEXT("was_dead"), bWasDead);
	Obj->SetBoolField(TEXT("triggered"), true);
	Obj->SetStringField(TEXT("method"), bForcedSuicide ? TEXT("AFGPlayerController::Suicide+StartRespawn") : TEXT("AFGPlayerController::StartRespawn"));
	Obj->SetBoolField(TEXT("forced"), bForcedSuicide);
	if (HealthNow >= 0.0)
	{
		Obj->SetNumberField(TEXT("health_before"), HealthNow);
	}
	Obj->SetStringField(TEXT("spawn_selection"), TEXT("Satisfactory AFGGameMode::ChoosePlayerStart"));
	Obj->SetStringField(TEXT("expected_spawn"), Expected);
	Obj->SetBoolField(TEXT("hub_placed"), bHubPlaced);
	Obj->SetBoolField(TEXT("hub_player_start_present"), bHasHubStart);
	Obj->SetBoolField(TEXT("placed_respawn_point_present"), bHasRespawnPoint);
	Obj->SetNumberField(TEXT("other_player_starts"), StartingPointStarts);
	Obj->SetBoolField(TEXT("starting_pod_present"), StartingPod != nullptr);
	if (StartingPod)
	{
		Obj->SetObjectField(TEXT("starting_pod_location"), MakeVectorJson(StartingPod->GetActorLocation()));
	}
	Obj->SetBoolField(TEXT("spawn_override_supported"), false);
	UE_LOG(LogPioneerAutopilot, Log, TEXT("POST /api/respawn: was_dead=%d forced=%d expected_spawn=%s"), bWasDead ? 1 : 0, bForcedSuicide ? 1 : 0, *Expected);
	return MakeBody(true, Obj, 200);
}

// POST /api/load: reload a save (default "zero") through the same admin path the pause-menu Load Game uses.
FPAResponse FPAWorldBridge::LoadSave(const TSharedPtr<FJsonObject>& Body)
{
	FString SaveName = TEXT("zero");
	if (Body.IsValid())
	{
		Body->TryGetStringField(TEXT("save"), SaveName);
	}
	TSharedPtr<FJsonObject> Obj = MakeShared<FJsonObject>();
	Obj->SetStringField(TEXT("save"), SaveName);
	UWorld* World = GetGameWorld();
	AFGPlayerController* PC = World ? Cast<AFGPlayerController>(World->GetFirstPlayerController()) : nullptr;
	AFGAdminInterface* Admin = PC ? PC->GetAdminInterface() : nullptr;
	if (!Admin)
	{
		Obj->SetBoolField(TEXT("ok"), false);
		Obj->SetStringField(TEXT("reason"), World ? TEXT("admin_interface_not_ready") : TEXT("world_not_loaded"));
		return { 503, SerializeJson(Obj) };
	}
	Admin->LoadGameByName(SaveName);
	Obj->SetBoolField(TEXT("ok"), true);
	UE_LOG(LogPioneerAutopilot, Log, TEXT("POST /api/load: reloading save '%s'"), *SaveName);
	return { 200, SerializeJson(Obj) };
}

// Holster state: AFGCharacterPlayer::HasHolsteredEquipment() is protected in the public SML
// headers, so infer it from public API: the active arms slot holds an item but no
// equipment actor is equipped in ES_ARMS (and the Build Gun is not overriding the hand).
static bool PAHandHolstered(AFGCharacterPlayer* Pioneer)
{
	if (!Pioneer || Pioneer->IsBuildGunEquipped())
	{
		return false;
	}
	UFGInventoryComponentEquipment* Arms = Pioneer->GetEquipmentSlot(EEquipmentSlot::ES_ARMS);
	if (!Arms)
	{
		return false;
	}
	const int32 Idx = Arms->GetActiveIndex();
	FInventoryStack Stack;
	const bool bSlotHasItem = Idx >= 0 && Arms->GetStackFromIndex(Idx, Stack) && Stack.HasItems();
	if (!bSlotHasItem)
	{
		return false;
	}
	AFGEquipment* Eq = Pioneer->GetEquipmentInSlot(EEquipmentSlot::ES_ARMS);
	return Eq == nullptr || !Eq->IsEquipped();
}

// ---------------------------------------------------------------------------
// Hand-slot equipment (GAM-36): put an inventory item (e.g. Paleberry) into the
// pioneer's hand (ES_ARMS) using Satisfactory's own inventory drag-and-drop move
// and the arms-slot active index, so a real Left Click consumes it.
// ---------------------------------------------------------------------------
namespace
{
	FString PACompactItemName(const FString& In)
	{
		FString S = In.ToLower();
		S.ReplaceInline(TEXT(" "), TEXT(""));
		S.ReplaceInline(TEXT("_"), TEXT(""));
		S.ReplaceInline(TEXT("-"), TEXT(""));
		S.RemoveFromEnd(TEXT("."));
		return S;
	}

	// Map aliases / descriptor class names to the canonical compact display name.
	FString PACanonicalItemKey(const FString& In)
	{
		const FString K = PACompactItemName(In);
		if (K == TEXT("paleberry") || K == TEXT("paleberries") || K == TEXT("berry") || K == TEXT("descberry") || K == TEXT("descberryc")) return TEXT("paleberry");
		if (K == TEXT("berylnut") || K == TEXT("nut") || K == TEXT("descnut") || K == TEXT("descnutc")) return TEXT("berylnut");
		if (K == TEXT("baconagaric") || K == TEXT("shroom") || K == TEXT("descshroom") || K == TEXT("descshroomc")) return TEXT("baconagaric");
		if (K == TEXT("medicinalinhaler") || K == TEXT("inhaler") || K == TEXT("deschealthpack") || K == TEXT("deschealthpackc")) return TEXT("medicinalinhaler");
		FString Trimmed = K;
		Trimmed.RemoveFromEnd(TEXT("c"));
		if (K.StartsWith(TEXT("desc")) && K.EndsWith(TEXT("c")))
		{
			return Trimmed;
		}
		return K;
	}

	bool PAItemMatches(TSubclassOf<UFGItemDescriptor> ItemClass, const FString& WantKey, const FString& WantRaw)
	{
		if (!ItemClass)
		{
			return false;
		}
		const FText DisplayText = UFGItemDescriptor::GetItemName(ItemClass);
		FString Display = DisplayText.IsEmpty() ? FString() : DisplayText.ToString();
		FString Cls = ItemClass->GetName();
		Cls.RemoveFromEnd(TEXT("_C"));
		if (PACanonicalItemKey(Display) == WantKey || PACanonicalItemKey(Cls) == WantKey)
		{
			return true;
		}
		const FString RawKey = PACompactItemName(WantRaw);
		return PACompactItemName(Display) == RawKey || PACompactItemName(Cls) == RawKey;
	}

	int32 PAFindItemIndex(UFGInventoryComponent* Inv, const FString& WantKey, const FString& WantRaw, TSubclassOf<UFGItemDescriptor>& OutClass)
	{
		if (!Inv)
		{
			return INDEX_NONE;
		}
		const int32 Size = Inv->GetSizeLinear();
		for (int32 Idx = 0; Idx < Size; ++Idx)
		{
			FInventoryStack Stack;
			if (Inv->GetStackFromIndex(Idx, Stack) && Stack.HasItems() && PAItemMatches(Stack.Item.GetItemClass(), WantKey, WantRaw))
			{
				OutClass = Stack.Item.GetItemClass();
				return Idx;
			}
		}
		return INDEX_NONE;
	}
}

FPAResponse FPAWorldBridge::EquipHand(const TSharedPtr<FJsonObject>& Body)
{
	auto Reply = [](bool bOk, int32 Code, TSharedPtr<FJsonObject> Obj) -> FPAResponse
	{
		Obj->SetBoolField(TEXT("ok"), bOk);
		return { Code, SerializeJson(Obj) };
	};
	auto Fail = [&](int32 Code, const FString& Reason) -> FPAResponse
	{
		TSharedPtr<FJsonObject> Obj = MakeShared<FJsonObject>();
		Obj->SetStringField(TEXT("reason"), Reason);
		Obj->SetStringField(TEXT("slot"), TEXT("ES_ARMS"));
		return Reply(false, Code, Obj);
	};

	FString Wanted;
	if (Body.IsValid())
	{
		if (!Body->TryGetStringField(TEXT("item"), Wanted))
		{
			if (!Body->TryGetStringField(TEXT("item_name"), Wanted))
			{
				Body->TryGetStringField(TEXT("name"), Wanted);
			}
		}
	}
	Wanted.TrimStartAndEndInline();
	if (Wanted.IsEmpty())
	{
		return Fail(400, TEXT("missing_item"));
	}
	const FString WantKey = PACanonicalItemKey(Wanted);

	UWorld* World = GetGameWorld();
	if (!World)
	{
		return Fail(503, TEXT("world_not_loaded"));
	}
	AFGCharacterPlayer* Pioneer = GetPioneer(World);
	if (!Pioneer)
	{
		return Fail(409, TEXT("pioneer_not_present"));
	}
	if (UFGHealthComponent* Health = Pioneer->GetHealthComponent())
	{
		if (Health->IsDead())
		{
			return Fail(409, TEXT("pioneer_dead"));
		}
	}
	UFGInventoryComponent* Inv = Pioneer->GetInventory();
	UFGInventoryComponentEquipment* Arms = Pioneer->GetEquipmentSlot(EEquipmentSlot::ES_ARMS);
	if (!Inv || !Arms)
	{
		return Fail(503, TEXT("inventory_not_ready"));
	}
	if (!Inv->HasAuthority() || !Arms->HasAuthority())
	{
		return Fail(409, TEXT("not_authority"));
	}

	auto ActiveHandName = [&]() -> FString
	{
		if (Pioneer->IsBuildGunEquipped())
		{
			return TEXT("Build Gun");
		}
		const FInventoryItem Active = Pioneer->GetActiveEquipmentItem(EEquipmentSlot::ES_ARMS);
		return Active.GetItemClass() ? ItemShortName(Active.GetItemClass()) : FString();
	};
	auto HandHoldsWanted = [&]() -> bool
	{
		if (Pioneer->IsBuildGunEquipped() || PAHandHolstered(Pioneer))
		{
			return false;
		}
		const FInventoryItem Active = Pioneer->GetActiveEquipmentItem(EEquipmentSlot::ES_ARMS);
		return PAItemMatches(Active.GetItemClass(), WantKey, Wanted);
	};

	const FString HandBefore = ActiveHandName();
	const bool bWasHolstered = PAHandHolstered(Pioneer);
	FString Method = TEXT("already_in_hand");
	int32 ArmsIndex = INDEX_NONE;
	TSubclassOf<UFGItemDescriptor> ItemClass = nullptr;
	bool bMoved = false;
	int32 MovedFrom = INDEX_NONE;

	if (!HandHoldsWanted())
	{
		// 1) Already slotted in the arms (hand) equipment inventory?
		ArmsIndex = PAFindItemIndex(Arms, WantKey, Wanted, ItemClass);
		if (ArmsIndex != INDEX_NONE)
		{
			Method = TEXT("select_arms_slot");
		}
		else
		{
			// 2) Find it in the main inventory and move it into the arms slot.
			const int32 InvIndex = PAFindItemIndex(Inv, WantKey, Wanted, ItemClass);
			if (InvIndex == INDEX_NONE)
			{
				TSharedPtr<FJsonObject> Obj = MakeShared<FJsonObject>();
				Obj->SetStringField(TEXT("reason"), TEXT("item_not_in_inventory"));
				Obj->SetStringField(TEXT("item"), Wanted);
				Obj->SetStringField(TEXT("slot"), TEXT("ES_ARMS"));
				Obj->SetStringField(TEXT("active_equipment"), HandBefore);
				return Reply(false, 409, Obj);
			}
			if (!ItemClass->IsChildOf(UFGEquipmentDescriptor::StaticClass()))
			{
				return Fail(409, TEXT("item_is_not_equipment"));
			}
			const TSubclassOf<AFGEquipment> EquipClass = UFGEquipmentDescriptor::GetEquipmentClass(ItemClass);
			if (!EquipClass)
			{
				return Fail(409, TEXT("item_has_no_equipment_class"));
			}
			if (AFGEquipment::GetEquipmentSlot(EquipClass) != EEquipmentSlot::ES_ARMS)
			{
				return Fail(409, TEXT("item_not_hand_equipment"));
			}

			// Prefer an empty arms slot; otherwise reuse the active arms slot (swap back into inventory).
			const int32 ArmsSize = Arms->GetSizeLinear();
			for (int32 Idx = 0; Idx < ArmsSize; ++Idx)
			{
				FInventoryStack Stack;
				const bool bHas = Arms->GetStackFromIndex(Idx, Stack) && Stack.HasItems();
				if (!bHas && Arms->IsItemAllowed(ItemClass, Idx))
				{
					ArmsIndex = Idx;
					break;
				}
			}
			if (ArmsIndex == INDEX_NONE)
			{
				const int32 ActiveIdx = Arms->GetActiveIndex();
				ArmsIndex = (ActiveIdx >= 0 && ActiveIdx < ArmsSize) ? ActiveIdx : 0;
			}
			if (!UFGInventoryLibrary::MoveInventoryItem(Inv, InvIndex, Arms, ArmsIndex))
			{
				return Fail(409, TEXT("move_to_hand_slot_failed"));
			}
			bMoved = true;
			MovedFrom = InvIndex;
			Method = TEXT("move_inventory_to_arms_slot");
		}

		// Make that arms slot the active hand equipment (same as picking it in the hand radial menu).
		if (Arms->GetActiveIndex() != ArmsIndex)
		{
			Arms->SetActiveEquipmentIndex(ArmsIndex);
		}
	}

	// The Build Gun overrides the hand slot; put it away so the hand item is the active one.
	if (Pioneer->IsBuildGunEquipped())
	{
		Pioneer->UnequipBuildGun();
	}
	// Unholster so the item is actually in the hand and Left Click uses it.
	if (PAHandHolstered(Pioneer))
	{
		Pioneer->ToggleEquipment();
	}

	const bool bConfirmed = HandHoldsWanted();
	const FInventoryItem ActiveNow = Pioneer->GetActiveEquipmentItem(EEquipmentSlot::ES_ARMS);
	TSharedPtr<FJsonObject> Obj = MakeShared<FJsonObject>();
	Obj->SetStringField(TEXT("equipped"), bConfirmed && ActiveNow.GetItemClass() ? ItemShortName(ActiveNow.GetItemClass()) : FString());
	Obj->SetStringField(TEXT("slot"), TEXT("ES_ARMS"));
	Obj->SetNumberField(TEXT("arms_index"), ArmsIndex != INDEX_NONE ? ArmsIndex : Arms->GetActiveIndex());
	Obj->SetStringField(TEXT("method"), Method);
	Obj->SetBoolField(TEXT("moved_from_inventory"), bMoved);
	if (bMoved)
	{
		Obj->SetNumberField(TEXT("inventory_index"), MovedFrom);
	}
	Obj->SetStringField(TEXT("hand_before"), HandBefore);
	Obj->SetBoolField(TEXT("was_holstered"), bWasHolstered);
	Obj->SetBoolField(TEXT("hands_holstered"), PAHandHolstered(Pioneer));
	Obj->SetStringField(TEXT("active_equipment"), ActiveHandName());
	Obj->SetBoolField(TEXT("confirmed_in_hand"), bConfirmed);
	if (!bConfirmed)
	{
		Obj->SetStringField(TEXT("reason"), TEXT("equip_not_confirmed"));
	}
	UE_LOG(LogPioneerAutopilot, Log, TEXT("POST /api/physical/equip_hand: item=%s method=%s confirmed=%d active=%s"),
		*Wanted, *Method, bConfirmed ? 1 : 0, *ActiveHandName());
	return Reply(bConfirmed, bConfirmed ? 200 : 409, Obj);
}
