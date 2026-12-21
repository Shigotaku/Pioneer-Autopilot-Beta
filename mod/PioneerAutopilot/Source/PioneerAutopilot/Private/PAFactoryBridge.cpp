// Copyright (c) 2026 Sora Shigotaku. MIT License.
#include "PAWorldBridge.h"

#include "PAAutopilotController.h"
#include "PARuntime.h"
#include "Equipment/FGBuildGun.h"
#include "Equipment/FGBuildGunBuild.h"
#include "Buildables/FGBuildable.h"
#include "Buildables/FGBuildableFactory.h"
#include "Buildables/FGBuildableManufacturer.h"
#include "Engine/World.h"
#include "EngineUtils.h"
#include "FGBuildableSubsystem.h"
#include "FGCharacterPlayer.h"
#include "FGConstructDisqualifier.h"
#include "FGFactoryConnectionComponent.h"
#include "FGGameState.h"
#include "FGInventoryComponent.h"
#include "FGPowerConnectionComponent.h"
#include "FGRecipe.h"
#include "FGRecipeManager.h"
#include "Hologram/FGConveyorBeltHologram.h"
#include "Hologram/FGHologram.h"
#include "Hologram/FGWireHologram.h"
#include "ItemAmount.h"
#include "Resources/FGBuildDescriptor.h"
#include "Resources/FGBuildingDescriptor.h"
#include "Resources/FGItemDescriptor.h"
#include "Resources/FGResourceNode.h"

namespace
{
	FString GetStrParam(const TSharedPtr<FJsonObject>& Body, const TCHAR* Field, const FString& Fallback = FString())
	{
		FString Value;
		if (Body.IsValid() && Body->TryGetStringField(Field, Value))
		{
			return Value;
		}
		return Fallback;
	}

	double GetNumParam(const TSharedPtr<FJsonObject>& Body, const TCHAR* Field, double Fallback)
	{
		if (!Body.IsValid())
		{
			return Fallback;
		}
		double Value = Fallback;
		if (Body->TryGetNumberField(Field, Value))
		{
			return Value;
		}
		FString StrVal;
		if (Body->TryGetStringField(Field, StrVal) && !StrVal.IsEmpty())
		{
			return FCString::Atod(*StrVal);
		}
		return Fallback;
	}

	bool GetBoolParam(const TSharedPtr<FJsonObject>& Body, const TCHAR* Field, bool Fallback)
	{
		if (!Body.IsValid())
		{
			return Fallback;
		}
		bool Value = Fallback;
		if (Body->TryGetBoolField(Field, Value))
		{
			return Value;
		}
		FString StrVal;
		if (Body->TryGetStringField(Field, StrVal))
		{
			return StrVal == TEXT("1") || StrVal.Equals(TEXT("true"), ESearchCase::IgnoreCase);
		}
		return Fallback;
	}

	FString PurityString(EResourcePurity Purity)
	{
		switch (Purity)
		{
		case EResourcePurity::RP_Inpure: return TEXT("impure");
		case EResourcePurity::RP_Pure: return TEXT("pure");
		default: return TEXT("normal");
		}
	}

	FString DirectionString(EFactoryConnectionDirection Dir)
	{
		switch (Dir)
		{
		case EFactoryConnectionDirection::FCD_INPUT: return TEXT("input");
		case EFactoryConnectionDirection::FCD_OUTPUT: return TEXT("output");
		case EFactoryConnectionDirection::FCD_ANY: return TEXT("any");
		case EFactoryConnectionDirection::FCD_SNAP_ONLY: return TEXT("snap_only");
		default: return TEXT("unknown");
		}
	}

	FString CollectDisqualifiers(AFGHologram* Hologram)
	{
		TArray<TSubclassOf<UFGConstructDisqualifier>> Disqualifiers;
		Hologram->GetConstructDisqualifiers(Disqualifiers);
		TArray<FString> Reasons;
		for (TSubclassOf<UFGConstructDisqualifier> D : Disqualifiers)
		{
			if (D)
			{
				Reasons.Add(D->GetName());
			}
		}
		return Reasons.Num() > 0 ? FString::Join(Reasons, TEXT(", ")) : TEXT("unknown placement disqualifier");
	}

	FHitResult MakeActorHit(AActor* Target, const FVector& Location, const FVector& Normal)
	{
		FHitResult Hit;
		Hit.bBlockingHit = true;
		Hit.Location = Location;
		Hit.ImpactPoint = Location;
		Hit.Normal = Normal.GetSafeNormal();
		Hit.ImpactNormal = Normal.GetSafeNormal();
		if (Target)
		{
			Hit.HitObjectHandle = FActorInstanceHandle(Target);
		}
		return Hit;
	}

	UFGFactoryConnectionComponent* FindFactoryConn(AFGBuildable* Buildable, const FString& WantedName, bool bWantOutput)
	{
		if (!Buildable)
		{
			return nullptr;
		}
		TArray<UFGFactoryConnectionComponent*> Conns;
		Buildable->GetComponents<UFGFactoryConnectionComponent>(Conns);
		if (!WantedName.IsEmpty())
		{
			for (UFGFactoryConnectionComponent* C : Conns)
			{
				if (C && C->GetName().Equals(WantedName, ESearchCase::IgnoreCase))
				{
					return C;
				}
			}
			return nullptr;
		}
		const EFactoryConnectionDirection Preferred = bWantOutput
			? EFactoryConnectionDirection::FCD_OUTPUT
			: EFactoryConnectionDirection::FCD_INPUT;
		UFGFactoryConnectionComponent* AnyFallback = nullptr;
		for (UFGFactoryConnectionComponent* C : Conns)
		{
			if (!C || C->IsConnected())
			{
				continue;
			}
			if (C->GetDirection() == Preferred)
			{
				return C;
			}
			if (!AnyFallback && C->GetDirection() == EFactoryConnectionDirection::FCD_ANY)
			{
				AnyFallback = C;
			}
		}
		return AnyFallback;
	}

	UFGPowerConnectionComponent* FindPowerConn(AFGBuildable* Buildable, const FString& WantedName)
	{
		if (!Buildable)
		{
			return nullptr;
		}
		TArray<UFGPowerConnectionComponent*> Conns;
		Buildable->GetComponents<UFGPowerConnectionComponent>(Conns);
		if (!WantedName.IsEmpty())
		{
			for (UFGPowerConnectionComponent* C : Conns)
			{
				if (C && C->GetName().Equals(WantedName, ESearchCase::IgnoreCase))
				{
					return C;
				}
			}
			return nullptr;
		}
		for (UFGPowerConnectionComponent* C : Conns)
		{
			if (C && C->GetNumFreeConnections() > 0)
			{
				return C;
			}
		}
		return Conns.Num() > 0 ? Conns[0] : nullptr;
	}
}

bool FPAWorldBridge::IsNoCostMode(UWorld* World)
{
	if (!World)
	{
		return false;
	}
	if (AFGGameState* GS = World->GetGameState<AFGGameState>())
	{
		return GS->GetCheatNoCost();
	}
	return false;
}

bool FPAWorldBridge::IsBuildRecipe(TSubclassOf<UFGRecipe> Recipe)
{
	if (!Recipe)
	{
		return false;
	}
	if (NormalizeClassName(Recipe.Get()).StartsWith(TEXT("Recipe_Build")))
	{
		return true;
	}
	for (const FItemAmount& Product : UFGRecipe::GetProducts(Recipe))
	{
		if (Product.ItemClass && Product.ItemClass->IsChildOf(UFGBuildDescriptor::StaticClass()))
		{
			return true;
		}
	}
	return false;
}

TSharedPtr<FJsonObject> FPAWorldBridge::MakeRotatorJson(const FRotator& Rot)
{
	TSharedPtr<FJsonObject> Obj = MakeShared<FJsonObject>();
	Obj->SetNumberField(TEXT("pitch"), Rot.Pitch);
	Obj->SetNumberField(TEXT("yaw"), Rot.Yaw);
	Obj->SetNumberField(TEXT("roll"), Rot.Roll);
	return Obj;
}

AFGBuildable* FPAWorldBridge::FindBuildableById(UWorld* World, const FString& BuildingId)
{
	if (!World || BuildingId.IsEmpty())
	{
		return nullptr;
	}
	if (AFGBuildableSubsystem* Sub = AFGBuildableSubsystem::Get(World))
	{
		for (AFGBuildable* B : Sub->GetAllBuildablesRef())
		{
			if (B && B->GetName().Equals(BuildingId, ESearchCase::IgnoreCase))
			{
				return B;
			}
		}
	}
	return nullptr;
}

TSharedPtr<FJsonObject> FPAWorldBridge::SerializeBuildableJson(AFGBuildable* Buildable)
{
	TSharedPtr<FJsonObject> Obj = MakeShared<FJsonObject>();
	if (!Buildable)
	{
		return Obj;
	}

	Obj->SetStringField(TEXT("id"), Buildable->GetName());
	Obj->SetStringField(TEXT("class"), NormalizeClassName(Buildable->GetClass()));
	Obj->SetObjectField(TEXT("position"), MakeVectorJson(Buildable->GetActorLocation()));
	Obj->SetObjectField(TEXT("rotation"), MakeRotatorJson(Buildable->GetActorRotation()));

	FVector BoundsOrigin, BoundsExtent;
	Buildable->GetActorBounds(false, BoundsOrigin, BoundsExtent);
	Obj->SetObjectField(TEXT("bounds_origin"), MakeVectorJson(BoundsOrigin));
	Obj->SetObjectField(TEXT("bounds_extent"), MakeVectorJson(BoundsExtent));

	if (AFGBuildableFactory* Factory = Cast<AFGBuildableFactory>(Buildable))
	{
		Obj->SetBoolField(TEXT("has_power"), Factory->HasPower());
		Obj->SetBoolField(TEXT("is_producing"), Factory->IsProducing());
		Obj->SetNumberField(TEXT("power_consumption"), Factory->GetProducingPowerConsumption());
	}

	if (AFGBuildableManufacturer* Mfg = Cast<AFGBuildableManufacturer>(Buildable))
	{
		TSubclassOf<UFGRecipe> Active = Mfg->GetCurrentRecipe();
		Obj->SetStringField(TEXT("recipe"), Active ? RecipeShortName(Active) : TEXT(""));
		Obj->SetStringField(TEXT("recipe_class"), Active ? NormalizeClassName(Active.Get()) : TEXT(""));
	}

	TArray<TSharedPtr<FJsonValue>> FactoryConnsJson;
	TArray<UFGFactoryConnectionComponent*> FactoryConns;
	Buildable->GetComponents<UFGFactoryConnectionComponent>(FactoryConns);
	for (UFGFactoryConnectionComponent* C : FactoryConns)
	{
		if (!C) { continue; }
		TSharedPtr<FJsonObject> CJson = MakeShared<FJsonObject>();
		CJson->SetStringField(TEXT("name"), C->GetName());
		CJson->SetStringField(TEXT("direction"), DirectionString(C->GetDirection()));
		CJson->SetBoolField(TEXT("connected"), C->IsConnected());
		FString ConnectedTo;
		if (UFGFactoryConnectionComponent* Other = C->GetConnection())
		{
			if (AFGBuildable* OuterB = Other->GetOuterBuildable())
			{
				ConnectedTo = OuterB->GetName();
			}
		}
		CJson->SetStringField(TEXT("connected_to"), ConnectedTo);
		CJson->SetObjectField(TEXT("position"), MakeVectorJson(C->GetConnectorLocation()));
		CJson->SetObjectField(TEXT("normal"), MakeVectorJson(C->GetConnectorNormal()));
		FactoryConnsJson.Add(MakeShared<FJsonValueObject>(CJson));
	}
	Obj->SetArrayField(TEXT("factory_connections"), FactoryConnsJson);

	TArray<TSharedPtr<FJsonValue>> PowerConnsJson;
	TArray<UFGPowerConnectionComponent*> PowerConns;
	Buildable->GetComponents<UFGPowerConnectionComponent>(PowerConns);
	for (UFGPowerConnectionComponent* P : PowerConns)
	{
		if (!P) { continue; }
		TSharedPtr<FJsonObject> PJson = MakeShared<FJsonObject>();
		PJson->SetStringField(TEXT("name"), P->GetName());
		PJson->SetBoolField(TEXT("connected"), P->IsConnected() != 0);
		PJson->SetNumberField(TEXT("circuit_id"), P->GetCircuitID());
		PJson->SetNumberField(TEXT("num_connections"), P->GetNumConnections());
		PJson->SetNumberField(TEXT("max_connections"), P->GetMaxNumConnections());
		PJson->SetNumberField(TEXT("free_connections"), P->GetNumFreeConnections());
		PJson->SetObjectField(TEXT("position"), MakeVectorJson(P->GetComponentLocation()));
		PowerConnsJson.Add(MakeShared<FJsonValueObject>(PJson));
	}
	Obj->SetArrayField(TEXT("power_connections"), PowerConnsJson);

	return Obj;
}

TSubclassOf<UFGRecipe> FPAWorldBridge::FindBestConveyorRecipe(UWorld* World, const FString& Requested) const
{
	if (!Requested.IsEmpty())
	{
		return FindAvailableRecipe(World, Requested, true);
	}
	static const TCHAR* Tiers[] = {
		TEXT("Recipe_ConveyorBeltMk6"),
		TEXT("Recipe_ConveyorBeltMk5"),
		TEXT("Recipe_ConveyorBeltMk4"),
		TEXT("Recipe_ConveyorBeltMk3"),
		TEXT("Recipe_ConveyorBeltMk2"),
		TEXT("Recipe_ConveyorBeltMk1"),
	};
	for (const TCHAR* Tier : Tiers)
	{
		if (TSubclassOf<UFGRecipe> Found = FindAvailableRecipe(World, Tier, true))
		{
			return Found;
		}
	}
	return FindAvailableRecipe(World, TEXT("ConveyorBelt"), true);
}

// ============================================================================
// GET /api/recipes
// ============================================================================
FPAResponse FPAWorldBridge::GetRecipes(const TSharedPtr<FJsonObject>& Body)
{
	UWorld* World = GetGameWorld();
	AFGRecipeManager* RecipeMgr = World ? AFGRecipeManager::Get(World) : nullptr;
	if (!World || !RecipeMgr)
	{
		return FPAResponse::Error(503, TEXT("Recipe manager not available"));
	}

	TArray<TSharedPtr<FJsonValue>> ProductionJson;
	TArray<TSharedPtr<FJsonValue>> BuildJson;

	for (TSubclassOf<UFGRecipe> Recipe : RecipeMgr->GetAllAvailableRecipes())
	{
		if (!Recipe)
		{
			continue;
		}
		const FString ClassName = NormalizeClassName(Recipe.Get());
		const FString DisplayName = RecipeShortName(Recipe);
		const TArray<FItemAmount> Ingredients = UFGRecipe::GetIngredients(World, Recipe);
		const TArray<FItemAmount> Products = UFGRecipe::GetProducts(Recipe);

		if (IsBuildRecipe(Recipe))
		{
			TSharedPtr<FJsonObject> RObj = MakeShared<FJsonObject>();
			RObj->SetStringField(TEXT("class"), ClassName);
			RObj->SetStringField(TEXT("name"), DisplayName);
			RObj->SetArrayField(TEXT("ingredients"), ItemAmountsJson(Ingredients));

			FString BuildableClass;
			float PowerConsumption = 0.0f;
			float PowerProduction = 0.0f;
			for (const FItemAmount& Prod : Products)
			{
				if (Prod.ItemClass && Prod.ItemClass->IsChildOf(UFGBuildingDescriptor::StaticClass()))
				{
					TSubclassOf<UFGBuildingDescriptor> BDesc(Prod.ItemClass.Get());
					if (TSubclassOf<AFGBuildable> BClass = UFGBuildingDescriptor::GetBuildableClass(BDesc))
					{
						BuildableClass = NormalizeClassName(BClass.Get());
					}
					PowerConsumption = UFGBuildingDescriptor::GetPowerConsumption(BDesc);
					PowerProduction = UFGBuildingDescriptor::GetPowerProduction(BDesc);
					break;
				}
			}
			RObj->SetStringField(TEXT("buildable_class"), BuildableClass);
			RObj->SetNumberField(TEXT("power_consumption"), PowerConsumption);
			RObj->SetNumberField(TEXT("power_production"), PowerProduction);
			BuildJson.Add(MakeShared<FJsonValueObject>(RObj));
		}
		else
		{
			TSharedPtr<FJsonObject> RObj = MakeShared<FJsonObject>();
			RObj->SetStringField(TEXT("class"), ClassName);
			RObj->SetStringField(TEXT("name"), DisplayName);
			RObj->SetNumberField(TEXT("duration"), UFGRecipe::GetManufacturingDuration(Recipe));
			RObj->SetArrayField(TEXT("inputs"), ItemAmountsJson(Ingredients));
			RObj->SetArrayField(TEXT("outputs"), ItemAmountsJson(Products));

			TArray<TSharedPtr<FJsonValue>> ProducedInJson;
			for (TSubclassOf<UObject> Producer : UFGRecipe::GetProducedIn(Recipe))
			{
				if (Producer)
				{
					ProducedInJson.Add(MakeShared<FJsonValueString>(NormalizeClassName(Producer.Get())));
				}
			}
			RObj->SetArrayField(TEXT("produced_in"), ProducedInJson);
			ProductionJson.Add(MakeShared<FJsonValueObject>(RObj));
		}
	}

	TSharedPtr<FJsonObject> Data = MakeShared<FJsonObject>();
	Data->SetArrayField(TEXT("production_recipes"), ProductionJson);
	Data->SetArrayField(TEXT("build_recipes"), BuildJson);
	Data->SetBoolField(TEXT("no_cost_mode"), IsNoCostMode(World));
	return FPAResponse::Ok(FString::Printf(TEXT("%d production recipes, %d build recipes"), ProductionJson.Num(), BuildJson.Num()), Data);
}

// ============================================================================
// GET /api/world/nodes
// ============================================================================
FPAResponse FPAWorldBridge::GetWorldNodes(const TSharedPtr<FJsonObject>& Body)
{
	UWorld* World = GetGameWorld();
	AFGCharacterPlayer* Pioneer = GetPioneer(World);
	if (!World || !Pioneer)
	{
		return FPAResponse::Error(503, TEXT("World or pioneer not available"));
	}

	const double Radius = GetNumParam(Body, TEXT("radius"), 50000.0);
	const FString ResourceFilter = GetStrParam(Body, TEXT("resource"));
	const bool bUnoccupiedOnly = GetBoolParam(Body, TEXT("unoccupied_only"), false);
	const FVector PioneerLoc = Pioneer->GetActorLocation();

	struct FNodeEntry
	{
		double Dist;
		TSharedPtr<FJsonObject> Json;
	};
	TArray<FNodeEntry> Entries;

	for (TActorIterator<AFGResourceNode> It(World); It; ++It)
	{
		AFGResourceNode* Node = *It;
		if (!Node)
		{
			continue;
		}
		if (bUnoccupiedOnly && Node->IsOccupied())
		{
			continue;
		}
		const double Dist = FVector::Dist(PioneerLoc, Node->GetActorLocation());
		if (Radius > 0.0 && Dist > Radius)
		{
			continue;
		}
		TSubclassOf<UFGResourceDescriptor> ResClass = Node->GetResourceClass();
		const FString ResName = ItemShortName(ResClass);
		const FString ResClassName = NormalizeClassName(ResClass.Get());
		if (!ResourceFilter.IsEmpty() && !ResName.Contains(ResourceFilter) && !ResClassName.Contains(ResourceFilter))
		{
			continue;
		}

		TSharedPtr<FJsonObject> NObj = MakeShared<FJsonObject>();
		NObj->SetStringField(TEXT("id"), Node->GetName());
		NObj->SetStringField(TEXT("resource"), ResName);
		NObj->SetStringField(TEXT("resource_class"), ResClassName);
		NObj->SetStringField(TEXT("purity"), PurityString(Node->GetResourcePurity()));
		NObj->SetNumberField(TEXT("extract_multiplier"), Node->GetExtractMultiplier());
		NObj->SetBoolField(TEXT("occupied"), Node->IsOccupied());
		NObj->SetObjectField(TEXT("position"), MakeVectorJson(Node->GetActorLocation()));
		NObj->SetNumberField(TEXT("distance"), Dist);
		Entries.Add({ Dist, NObj });
	}

	Entries.Sort([](const FNodeEntry& A, const FNodeEntry& B) { return A.Dist < B.Dist; });

	TArray<TSharedPtr<FJsonValue>> NodesJson;
	for (const FNodeEntry& E : Entries)
	{
		NodesJson.Add(MakeShared<FJsonValueObject>(E.Json));
	}

	TSharedPtr<FJsonObject> Data = MakeShared<FJsonObject>();
	Data->SetArrayField(TEXT("nodes"), NodesJson);
	Data->SetObjectField(TEXT("pioneer_position"), MakeVectorJson(PioneerLoc));
	return FPAResponse::Ok(FString::Printf(TEXT("Found %d resource nodes"), NodesJson.Num()), Data);
}

// ============================================================================
// GET /api/factory/layout
// ============================================================================
FPAResponse FPAWorldBridge::GetFactoryLayout(const TSharedPtr<FJsonObject>& Body)
{
	UWorld* World = GetGameWorld();
	AFGCharacterPlayer* Pioneer = GetPioneer(World);
	AFGBuildableSubsystem* Sub = World ? AFGBuildableSubsystem::Get(World) : nullptr;
	if (!World || !Pioneer || !Sub)
	{
		return FPAResponse::Error(503, TEXT("Factory subsystem not available"));
	}

	const double Radius = GetNumParam(Body, TEXT("radius"), 30000.0);
	FVector Center = Pioneer->GetActorLocation();
	if (Body.IsValid() && (Body->HasField(TEXT("x")) || Body->HasField(TEXT("y"))))
	{
		Center.X = GetNumParam(Body, TEXT("x"), Center.X);
		Center.Y = GetNumParam(Body, TEXT("y"), Center.Y);
		Center.Z = GetNumParam(Body, TEXT("z"), Center.Z);
	}

	TArray<TSharedPtr<FJsonValue>> BuildablesJson;
	for (AFGBuildable* B : Sub->GetAllBuildablesRef())
	{
		if (!B)
		{
			continue;
		}
		if (Radius > 0.0 && FVector::Dist(Center, B->GetActorLocation()) > Radius)
		{
			continue;
		}
		BuildablesJson.Add(MakeShared<FJsonValueObject>(SerializeBuildableJson(B)));
	}

	TSharedPtr<FJsonObject> Data = MakeShared<FJsonObject>();
	Data->SetArrayField(TEXT("buildables"), BuildablesJson);
	Data->SetObjectField(TEXT("center"), MakeVectorJson(Center));
	Data->SetNumberField(TEXT("radius"), Radius);
	return FPAResponse::Ok(FString::Printf(TEXT("Found %d buildables"), BuildablesJson.Num()), Data);
}


namespace
{
	constexpr double PhysicalBuildReachCm = 2500.0;
	constexpr double PhysicalMachineReachCm = 500.0;

	AFGHologram* EquipBuildGunAndGetHologram(AFGCharacterPlayer* Pioneer, TSubclassOf<UFGRecipe> Recipe, AFGBuildGun*& OutBuildGun)
	{
		OutBuildGun = Pioneer ? Pioneer->GetBuildGun() : nullptr;
		if (!OutBuildGun || !Recipe)
		{
			return nullptr;
		}
		if (!Pioneer->IsBuildGunEquipped())
		{
			Pioneer->ToggleBuildGun();
		}
		OutBuildGun->GotoBuildState(Recipe);
		UFGBuildGunStateBuild* BuildState = Cast<UFGBuildGunStateBuild>(OutBuildGun->GetBuildGunStateFor(EBuildGunState::BGS_BUILD));
		if (!BuildState)
		{
			return nullptr;
		}
		AFGHologram* Holo = BuildState->GetHologram();
		if (!Holo)
		{
			BuildState->SetActiveRecipe(Recipe);
			Holo = BuildState->GetHologram();
		}
		return Holo;
	}
}

// ============================================================================
// POST /api/physical/build (and /api/build/place) — Real Build Gun Hologram
// ============================================================================
FPAResponse FPAWorldBridge::BuildPlace(const TSharedPtr<FJsonObject>& Body)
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

	const FString What = GetStrParam(Body, TEXT("recipe"), GetStrParam(Body, TEXT("type")));
	TSubclassOf<UFGRecipe> Recipe = FindAvailableRecipe(World, What, true);
	if (!Recipe)
	{
		return FPAResponse::Error(404, FString::Printf(TEXT("Building recipe not available: %s"), *What));
	}

	const bool bNoCost = IsNoCostMode(World);
	FVector Location = Pioneer->GetActorLocation() + Pioneer->GetActorForwardVector() * 500.0f;
	ReadVectorJson(Body, Location);
	const float Yaw = static_cast<float>(GetNumParam(Body, TEXT("yaw"), Pioneer->GetActorRotation().Yaw));
	const bool bSnapGrid = GetBoolParam(Body, TEXT("snap_to_grid"), false);
	const bool bExactZ = GetBoolParam(Body, TEXT("exact_z"), false);
	const bool bPreviewOnly = GetBoolParam(Body, TEXT("preview_only"), false);
	const FString ResourceNodeId = GetStrParam(Body, TEXT("resource_node_id"));

	AFGResourceNode* TargetNode = nullptr;
	if (!ResourceNodeId.IsEmpty())
	{
		for (TActorIterator<AFGResourceNode> It(World); It; ++It)
		{
			if (*It && It->GetName().Equals(ResourceNodeId, ESearchCase::IgnoreCase))
			{
				TargetNode = *It;
				break;
			}
		}
		if (!TargetNode)
		{
			return FPAResponse::Error(404, FString::Printf(TEXT("Resource node not found: %s"), *ResourceNodeId));
		}
		Location = TargetNode->GetActorLocation();
	}
	else if (bSnapGrid)
	{
		Location.X = FMath::RoundToDouble(Location.X / 800.0) * 800.0;
		Location.Y = FMath::RoundToDouble(Location.Y / 800.0) * 800.0;
	}

	const double Dist = FVector::Dist(Pioneer->GetActorLocation(), Location);
	if (Dist > PhysicalBuildReachCm)
	{
		TSharedPtr<FJsonObject> Data = MakeShared<FJsonObject>();
		Data->SetBoolField(TEXT("needs_move"), true);
		Data->SetObjectField(TEXT("position"), MakeVectorJson(Location));
		Data->SetNumberField(TEXT("distance"), Dist);
		return FPAResponse::Ok(TEXT("Build target is out of Build Gun reach (<= 2500cm); walk closer first"), Data);
	}

	const TArray<FItemAmount> BaseCost = UFGRecipe::GetIngredients(World, Recipe);
	if (!bNoCost)
	{
		for (const FItemAmount& C : BaseCost)
		{
			if (Inv->GetNumItems(C.ItemClass) < C.Amount)
			{
				return FPAResponse::Error(409, FString::Printf(TEXT("Missing %s: need %d, have %d"),
					*ItemShortName(C.ItemClass), C.Amount, Inv->GetNumItems(C.ItemClass)));
			}
		}
	}

	if (APAAutopilotController* Controller = Runtime ? Runtime->GetController(World) : nullptr)
	{
		Controller->SetLookTarget(Location, 1.8f);
	}

	AFGBuildGun* BuildGun = nullptr;
	AFGHologram* Hologram = EquipBuildGunAndGetHologram(Pioneer, Recipe, BuildGun);
	if (!Hologram || !BuildGun)
	{
		return FPAResponse::Error(503, TEXT("Build Gun hologram not ready; retry once equipped"));
	}

	FHitResult Hit = MakeActorHit(nullptr, Location, FVector::UpVector);
	if (TargetNode)
	{
		Hit = MakeActorHit(TargetNode, Location, FVector::UpVector);
		Hologram->TrySnapToActor(Hit);
		Hologram->SetHologramLocationAndRotation(Hit);
		Hologram->SetActorRotation(FRotator(0.0f, Yaw, 0.0f));
	}
	else
	{
		if (!bExactZ)
		{
			FCollisionQueryParams TraceParams(SCENE_QUERY_STAT(PioneerAutopilotBuildPlaceTrace), false, Pioneer);
			TraceParams.AddIgnoredActor(Hologram);
			FHitResult GroundHit;
			if (World->LineTraceSingleByChannel(GroundHit, Location + FVector(0, 0, 5000), Location - FVector(0, 0, 5000), ECC_WorldStatic, TraceParams))
			{
				Hit = GroundHit;
				Location = GroundHit.ImpactPoint;
			}
		}
		Hologram->SetHologramLocationAndRotation(Hit);
		Hologram->SetActorLocationAndRotation(Location, FRotator(0.0f, Yaw, 0.0f));
	}

	Hologram->ValidatePlacementAndCost(bNoCost ? nullptr : Inv);
	if (!Hologram->CanConstruct())
	{
		const FString Reasons = CollectDisqualifiers(Hologram);
		return FPAResponse::Error(409, FString::Printf(TEXT("Cannot place %s: %s"), *What, *Reasons));
	}

	if (bPreviewOnly)
	{
		TSharedPtr<FJsonObject> Data = MakeShared<FJsonObject>();
		Data->SetBoolField(TEXT("preview"), true);
		Data->SetBoolField(TEXT("build_gun_equipped"), Pioneer->IsBuildGunEquipped());
		Data->SetObjectField(TEXT("position"), MakeVectorJson(Location));
		return FPAResponse::Ok(FString::Printf(TEXT("Aiming Build Gun hologram for %s"), *What), Data);
	}

	const TArray<FItemAmount> FinalCost = Hologram->GetCost(true);
	TArray<AActor*> Children;
	FNetConstructionID NetId;
	AActor* Built = Hologram->Construct(Children, NetId);
	BuildGun->GotoMenuState();
	if (!Built)
	{
		return FPAResponse::Error(409, TEXT("Build Gun hologram construction failed"));
	}

	if (!bNoCost)
	{
		const TArray<FItemAmount>& Deduct = FinalCost.Num() > 0 ? FinalCost : BaseCost;
		for (const FItemAmount& C : Deduct)
		{
			Inv->Remove(C.ItemClass, C.Amount);
		}
	}

	if (AFGBuildable* Buildable = Cast<AFGBuildable>(Built))
	{
		return FPAResponse::Ok(FString::Printf(TEXT("Placed %s with Build Gun"), *NormalizeClassName(Buildable->GetClass())), SerializeBuildableJson(Buildable));
	}

	TSharedPtr<FJsonObject> Data = MakeShared<FJsonObject>();
	Data->SetStringField(TEXT("id"), Built->GetName());
	Data->SetStringField(TEXT("class"), NormalizeClassName(Built->GetClass()));
	Data->SetObjectField(TEXT("position"), MakeVectorJson(Built->GetActorLocation()));
	return FPAResponse::Ok(FString::Printf(TEXT("Placed %s with Build Gun"), *NormalizeClassName(Built->GetClass())), Data);
}

// ============================================================================
// POST /api/build/recipe — Requires standing near machine (<= 500cm)
// ============================================================================
FPAResponse FPAWorldBridge::BuildSetRecipe(const TSharedPtr<FJsonObject>& Body)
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

	const FString BuildingId = GetStrParam(Body, TEXT("building_id"));
	const FString RecipeName = GetStrParam(Body, TEXT("recipe"));
	if (BuildingId.IsEmpty() || RecipeName.IsEmpty())
	{
		return FPAResponse::Error(400, TEXT("Provide building_id and recipe"));
	}

	AFGBuildable* Buildable = FindBuildableById(World, BuildingId);
	AFGBuildableManufacturer* Mfg = Cast<AFGBuildableManufacturer>(Buildable);
	if (!Mfg)
	{
		return FPAResponse::Error(404, FString::Printf(TEXT("Manufacturer not found: %s"), *BuildingId));
	}

	const double Dist = FVector::Dist(Pioneer->GetActorLocation(), Mfg->GetActorLocation());
	if (Dist > PhysicalMachineReachCm)
	{
		TSharedPtr<FJsonObject> Data = MakeShared<FJsonObject>();
		Data->SetBoolField(TEXT("needs_move"), true);
		Data->SetStringField(TEXT("building_id"), Mfg->GetName());
		Data->SetObjectField(TEXT("position"), MakeVectorJson(Mfg->GetActorLocation()));
		Data->SetNumberField(TEXT("distance"), Dist);
		return FPAResponse::Ok(TEXT("Machine is out of reach (<= 500cm); walk to it first"), Data);
	}

	if (APAAutopilotController* Controller = Runtime ? Runtime->GetController(World) : nullptr)
	{
		Controller->SetLookTarget(Mfg->GetActorLocation(), 1.2f);
	}

	FString CleanRecipe = RecipeName;
	CleanRecipe.RemoveFromEnd(TEXT("_C"));

	TSubclassOf<UFGRecipe> Matched = nullptr;
	TArray<TSubclassOf<UFGRecipe>> MachineRecipes;
	Mfg->GetAvailableRecipes(MachineRecipes);
	for (TSubclassOf<UFGRecipe> R : MachineRecipes)
	{
		if (!R) { continue; }
		const FString ClassName = NormalizeClassName(R.Get());
		if (ClassName.Equals(CleanRecipe, ESearchCase::IgnoreCase) || RecipeShortName(R).Equals(CleanRecipe, ESearchCase::IgnoreCase))
		{
			Matched = R;
			break;
		}
		if (!Matched && (ClassName.Contains(CleanRecipe) || RecipeShortName(R).Contains(CleanRecipe)))
		{
			Matched = R;
		}
	}
	if (!Matched)
	{
		Matched = FindAvailableRecipe(World, CleanRecipe, false);
	}
	if (!Matched)
	{
		return FPAResponse::Error(404, FString::Printf(TEXT("Recipe not available for %s: %s"), *BuildingId, *RecipeName));
	}

	Mfg->SetRecipe(Matched);

	TSharedPtr<FJsonObject> Data = MakeShared<FJsonObject>();
	Data->SetBoolField(TEXT("needs_move"), false);
	Data->SetStringField(TEXT("building_id"), Mfg->GetName());
	Data->SetStringField(TEXT("recipe"), RecipeShortName(Matched));
	Data->SetStringField(TEXT("recipe_class"), NormalizeClassName(Matched.Get()));
	return FPAResponse::Ok(FString::Printf(TEXT("Set recipe %s on %s"), *RecipeShortName(Matched), *Mfg->GetName()), Data);
}

// ============================================================================
// POST /api/physical/conveyor (and /api/build/conveyor) — Real Build Gun
// ============================================================================
FPAResponse FPAWorldBridge::BuildConveyor(const TSharedPtr<FJsonObject>& Body)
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

	const FString FromId = GetStrParam(Body, TEXT("from_building_id"));
	const FString ToId = GetStrParam(Body, TEXT("to_building_id"));
	const FString FromConnName = GetStrParam(Body, TEXT("from_connection"));
	const FString ToConnName = GetStrParam(Body, TEXT("to_connection"));
	const FString BeltReq = GetStrParam(Body, TEXT("recipe"));

	AFGBuildable* FromB = FindBuildableById(World, FromId);
	AFGBuildable* ToB = FindBuildableById(World, ToId);
	if (!FromB || !ToB)
	{
		return FPAResponse::Error(404, FString::Printf(TEXT("Buildable not found (from=%s, to=%s)"), *FromId, *ToId));
	}

	UFGFactoryConnectionComponent* FromConn = FindFactoryConn(FromB, FromConnName, true);
	UFGFactoryConnectionComponent* ToConn = FindFactoryConn(ToB, ToConnName, false);
	if (!FromConn || !ToConn)
	{
		return FPAResponse::Error(409, TEXT("Could not find free output/input conveyor connections on the specified buildings"));
	}
	if (FromConn->IsConnected() || ToConn->IsConnected())
	{
		return FPAResponse::Error(409, TEXT("One of the specified conveyor connections is already connected"));
	}

	const FVector Midpoint = (FromConn->GetConnectorLocation() + ToConn->GetConnectorLocation()) * 0.5;
	const double Dist = FVector::Dist(Pioneer->GetActorLocation(), Midpoint);
	if (Dist > PhysicalBuildReachCm)
	{
		TSharedPtr<FJsonObject> Data = MakeShared<FJsonObject>();
		Data->SetBoolField(TEXT("needs_move"), true);
		Data->SetObjectField(TEXT("position"), MakeVectorJson(Midpoint));
		Data->SetNumberField(TEXT("distance"), Dist);
		return FPAResponse::Ok(TEXT("Conveyor site is out of Build Gun reach (<= 2500cm); walk closer first"), Data);
	}

	TSubclassOf<UFGRecipe> BeltRecipe = FindBestConveyorRecipe(World, BeltReq);
	if (!BeltRecipe)
	{
		return FPAResponse::Error(404, TEXT("No conveyor belt recipe available"));
	}

	if (APAAutopilotController* Controller = Runtime ? Runtime->GetController(World) : nullptr)
	{
		Controller->SetLookTarget(Midpoint, 1.5f);
	}

	const bool bNoCost = IsNoCostMode(World);
	AFGBuildGun* BuildGun = nullptr;
	AFGHologram* RawHolo = EquipBuildGunAndGetHologram(Pioneer, BeltRecipe, BuildGun);
	AFGConveyorBeltHologram* BeltHolo = Cast<AFGConveyorBeltHologram>(RawHolo);
	if (!BeltHolo || !BuildGun)
	{
		return FPAResponse::Error(503, TEXT("Build Gun conveyor hologram not ready; retry once equipped"));
	}

	const FHitResult StartHit = MakeActorHit(FromB, FromConn->GetConnectorLocation(), FromConn->GetConnectorNormal());
	BeltHolo->TrySnapToActor(StartHit);
	BeltHolo->SetHologramLocationAndRotation(StartHit);
	BeltHolo->DoMultiStepPlacement(false);

	const FHitResult EndHit = MakeActorHit(ToB, ToConn->GetConnectorLocation(), ToConn->GetConnectorNormal());
	BeltHolo->TrySnapToActor(EndHit);
	BeltHolo->SetHologramLocationAndRotation(EndHit);

	BeltHolo->ValidatePlacementAndCost(bNoCost ? nullptr : Inv);
	if (!BeltHolo->CanConstruct())
	{
		const FString Reasons = CollectDisqualifiers(BeltHolo);
		BuildGun->GotoMenuState();
		return FPAResponse::Error(409, FString::Printf(TEXT("Cannot build conveyor %s -> %s: %s"), *FromId, *ToId, *Reasons));
	}

	const TArray<FItemAmount> Cost = BeltHolo->GetCost(true);
	if (!bNoCost)
	{
		for (const FItemAmount& C : Cost)
		{
			if (Inv->GetNumItems(C.ItemClass) < C.Amount)
			{
				BuildGun->GotoMenuState();
				return FPAResponse::Error(409, FString::Printf(TEXT("Missing %s for conveyor: need %d, have %d"),
					*ItemShortName(C.ItemClass), C.Amount, Inv->GetNumItems(C.ItemClass)));
			}
		}
	}

	TArray<AActor*> Children;
	FNetConstructionID NetId;
	AActor* Built = BeltHolo->Construct(Children, NetId);
	BuildGun->GotoMenuState();
	if (!Built)
	{
		return FPAResponse::Error(409, TEXT("Conveyor construction failed"));
	}

	if (!bNoCost)
	{
		for (const FItemAmount& C : Cost)
		{
			Inv->Remove(C.ItemClass, C.Amount);
		}
	}

	TSharedPtr<FJsonObject> Data = MakeShared<FJsonObject>();
	Data->SetStringField(TEXT("id"), Built->GetName());
	Data->SetStringField(TEXT("class"), NormalizeClassName(Built->GetClass()));
	Data->SetStringField(TEXT("from_building_id"), FromId);
	Data->SetStringField(TEXT("to_building_id"), ToId);
	return FPAResponse::Ok(FString::Printf(TEXT("Built conveyor %s -> %s with Build Gun"), *FromId, *ToId), Data);
}

// ============================================================================
// POST /api/physical/wire (and /api/build/wire) — Real Build Gun
// ============================================================================
FPAResponse FPAWorldBridge::BuildWire(const TSharedPtr<FJsonObject>& Body)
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

	const FString FromId = GetStrParam(Body, TEXT("from_building_id"));
	const FString ToId = GetStrParam(Body, TEXT("to_building_id"));
	const FString FromConnName = GetStrParam(Body, TEXT("from_connection"));
	const FString ToConnName = GetStrParam(Body, TEXT("to_connection"));
	const FString WireReq = GetStrParam(Body, TEXT("recipe"), TEXT("Recipe_PowerLine"));

	AFGBuildable* FromB = FindBuildableById(World, FromId);
	AFGBuildable* ToB = FindBuildableById(World, ToId);
	if (!FromB || !ToB)
	{
		return FPAResponse::Error(404, FString::Printf(TEXT("Buildable not found (from=%s, to=%s)"), *FromId, *ToId));
	}

	UFGPowerConnectionComponent* FromConn = FindPowerConn(FromB, FromConnName);
	UFGPowerConnectionComponent* ToConn = FindPowerConn(ToB, ToConnName);
	if (!FromConn || !ToConn)
	{
		return FPAResponse::Error(409, TEXT("Could not find free power connections on the specified buildings"));
	}

	const FVector Midpoint = (FromConn->GetComponentLocation() + ToConn->GetComponentLocation()) * 0.5;
	const double Dist = FVector::Dist(Pioneer->GetActorLocation(), Midpoint);
	if (Dist > PhysicalBuildReachCm)
	{
		TSharedPtr<FJsonObject> Data = MakeShared<FJsonObject>();
		Data->SetBoolField(TEXT("needs_move"), true);
		Data->SetObjectField(TEXT("position"), MakeVectorJson(Midpoint));
		Data->SetNumberField(TEXT("distance"), Dist);
		return FPAResponse::Ok(TEXT("Power wire site is out of Build Gun reach (<= 2500cm); walk closer first"), Data);
	}

	TSubclassOf<UFGRecipe> WireRecipe = FindAvailableRecipe(World, WireReq, true);
	if (!WireRecipe)
	{
		WireRecipe = FindAvailableRecipe(World, TEXT("PowerLine"), true);
	}
	if (!WireRecipe)
	{
		return FPAResponse::Error(404, TEXT("No power line recipe available"));
	}

	if (APAAutopilotController* Controller = Runtime ? Runtime->GetController(World) : nullptr)
	{
		Controller->SetLookTarget(Midpoint, 1.5f);
	}

	const bool bNoCost = IsNoCostMode(World);
	AFGBuildGun* BuildGun = nullptr;
	AFGHologram* RawHolo = EquipBuildGunAndGetHologram(Pioneer, WireRecipe, BuildGun);
	AFGWireHologram* WireHolo = Cast<AFGWireHologram>(RawHolo);
	if (!WireHolo || !BuildGun)
	{
		return FPAResponse::Error(503, TEXT("Build Gun wire hologram not ready; retry once equipped"));
	}

	const FHitResult StartHit = MakeActorHit(FromB, FromConn->GetComponentLocation(), FVector::UpVector);
	WireHolo->TrySnapToActor(StartHit);
	WireHolo->SetHologramLocationAndRotation(StartHit);
	WireHolo->DoMultiStepPlacement(false);

	const FHitResult EndHit = MakeActorHit(ToB, ToConn->GetComponentLocation(), FVector::UpVector);
	WireHolo->TrySnapToActor(EndHit);
	WireHolo->SetHologramLocationAndRotation(EndHit);

	WireHolo->ValidatePlacementAndCost(bNoCost ? nullptr : Inv);
	if (!WireHolo->CanConstruct())
	{
		const FString Reasons = CollectDisqualifiers(WireHolo);
		BuildGun->GotoMenuState();
		return FPAResponse::Error(409, FString::Printf(TEXT("Cannot build wire %s -> %s: %s"), *FromId, *ToId, *Reasons));
	}

	const TArray<FItemAmount> Cost = WireHolo->GetCost(true);
	if (!bNoCost)
	{
		for (const FItemAmount& C : Cost)
		{
			if (Inv->GetNumItems(C.ItemClass) < C.Amount)
			{
				BuildGun->GotoMenuState();
				return FPAResponse::Error(409, FString::Printf(TEXT("Missing %s for wire: need %d, have %d"),
					*ItemShortName(C.ItemClass), C.Amount, Inv->GetNumItems(C.ItemClass)));
			}
		}
	}

	TArray<AActor*> Children;
	FNetConstructionID NetId;
	AActor* Built = WireHolo->Construct(Children, NetId);
	BuildGun->GotoMenuState();
	if (!Built)
	{
		return FPAResponse::Error(409, TEXT("Power wire construction failed"));
	}

	if (!bNoCost)
	{
		for (const FItemAmount& C : Cost)
		{
			Inv->Remove(C.ItemClass, C.Amount);
		}
	}

	TSharedPtr<FJsonObject> Data = MakeShared<FJsonObject>();
	Data->SetStringField(TEXT("id"), Built->GetName());
	Data->SetStringField(TEXT("class"), NormalizeClassName(Built->GetClass()));
	Data->SetStringField(TEXT("from_building_id"), FromId);
	Data->SetStringField(TEXT("to_building_id"), ToId);
	return FPAResponse::Ok(FString::Printf(TEXT("Built power wire %s -> %s with Build Gun"), *FromId, *ToId), Data);
}
