// Copyright (c) 2026 Sora Shigotaku. MIT License.
#include "PAHttpServer.h"

#include "PARuntime.h"
#include "PAWorldBridge.h"
#include "Async/Async.h"
#include "HttpPath.h"
#include "HttpResultCallback.h"
#include "HttpServerModule.h"
#include "HttpServerRequest.h"
#include "HttpServerResponse.h"
#include "IHttpRouter.h"
#include "Serialization/JsonReader.h"
#include "Serialization/JsonSerializer.h"

namespace
{
	TUniquePtr<FHttpServerResponse> MakeJsonResponse(int32 Code, const FString& Json)
	{
		TUniquePtr<FHttpServerResponse> Resp = FHttpServerResponse::Create(Json, TEXT("application/json"));
		Resp->Code = static_cast<EHttpServerResponseCodes>(Code);
		Resp->Headers.Add(TEXT("Access-Control-Allow-Origin"), { TEXT("*") });
		return Resp;
	}

	// Hard cheat lock: cheat/console/give/teleport/unlock and cross-agent transfer endpoints.
	const TCHAR* const CheatBlockedPaths[] = {
		TEXT("/api/console"), TEXT("/api/cheat"), TEXT("/api/give"), TEXT("/api/teleport"), TEXT("/api/unlock"),
		TEXT("/api/transfer"), TEXT("/api/buddy/give"), TEXT("/api/buddy/transfer"),
		TEXT("/api/inventory/transfer"), TEXT("/api/inventory/add"),
	};
	// On the buddy port (8093) these routes act on the MAIN pioneer: cross-agent writes.
	const TCHAR* const BuddyHostWritePaths[] = {
		TEXT("/api/physical/interact"), TEXT("/api/physical/craft"), TEXT("/api/action/craft"),
		TEXT("/api/physical/build"), TEXT("/api/action/build"), TEXT("/api/build/place"), TEXT("/api/build/recipe"),
		TEXT("/api/physical/dismantle"), TEXT("/api/action/dismantle"),
		TEXT("/api/physical/conveyor"), TEXT("/api/build/conveyor"), TEXT("/api/physical/wire"), TEXT("/api/build/wire"),
		TEXT("/api/physical/hub"), TEXT("/api/action/milestone"),
	};

	bool IsListedPath(const TCHAR* Path, const TCHAR* const* List, int32 Num)
	{
		for (int32 i = 0; i < Num; ++i)
		{
			if (FCString::Stricmp(Path, List[i]) == 0)
			{
				return true;
			}
		}
		return false;
	}


	bool ParseJsonBody(const FHttpServerRequest& Request, TSharedPtr<FJsonObject>& OutObj)
	{
		if (Request.Body.Num() == 0)
		{
			OutObj = MakeShared<FJsonObject>();
			return true;
		}
		FUTF8ToTCHAR Converter(reinterpret_cast<const ANSICHAR*>(Request.Body.GetData()), Request.Body.Num());
		FString BodyStr(Converter.Length(), Converter.Get());
		TSharedRef<TJsonReader<>> Reader = TJsonReaderFactory<>::Create(BodyStr);
		return FJsonSerializer::Deserialize(Reader, OutObj) && OutObj.IsValid();
	}

	TSharedPtr<FJsonObject> QueryParamsToJson(const FHttpServerRequest& Request)
	{
		TSharedPtr<FJsonObject> Obj = MakeShared<FJsonObject>();
		for (const TPair<FString, FString>& Pair : Request.QueryParams)
		{
			Obj->SetStringField(Pair.Key, Pair.Value);
		}
		return Obj;
	}
}

FPAHttpServer::FPAHttpServer(UPARuntime* InRuntime, uint32 InPort)
	: Runtime(InRuntime)
	, Port(InPort)
{
}

FPAHttpServer::~FPAHttpServer()
{
	Stop();
}

void FPAHttpServer::Start()
{
	FHttpServerModule& HttpModule = FHttpServerModule::Get();
	Router = HttpModule.GetHttpRouter(Port);
	if (!Router.IsValid())
	{
		UE_LOG(LogPioneerAutopilot, Error, TEXT("Failed to bind HTTP router on port %u"), Port);
		return;
	}
	RegisterRoutes();
	HttpModule.StartAllListeners();
	UE_LOG(LogPioneerAutopilot, Log, TEXT("Pioneer Autopilot HTTP API listening on http://127.0.0.1:%u"), Port);
}

void FPAHttpServer::Stop()
{
	if (Router.IsValid())
	{
		for (const FHttpRouteHandle& Handle : RouteHandles)
		{
			Router->UnbindRoute(Handle);
		}
		RouteHandles.Empty();
		Router.Reset();
	}
}

void FPAHttpServer::RegisterRoutes()
{
	auto Bind = [this](const TCHAR* Path, EHttpServerRequestVerbs Verb,
		TFunction<FPAResponse(FPAWorldBridge&, const TSharedPtr<FJsonObject>&)> Handler,
		bool bExpectJsonBody)
	{
		TWeakObjectPtr<UPARuntime> WeakRuntime = Runtime;
		const bool bBuddyHostWrite = Port == 8093 && IsListedPath(Path, BuddyHostWritePaths, UE_ARRAY_COUNT(BuddyHostWritePaths));
		const FString PathStr(Path);
		FHttpRequestHandler ReqHandler = FHttpRequestHandler::CreateLambda(
			[WeakRuntime, bBuddyHostWrite, PathStr, Port = Port, Handler = MoveTemp(Handler), bExpectJsonBody](const FHttpServerRequest& Request, const FHttpResultCallback& OnComplete) -> bool
			{
				if (bBuddyHostWrite)
				{
					UE_LOG(LogTemp, Error, TEXT("[PioneerAutopilot] CHEAT_ACCESS_DISABLED: blocked cross-agent write to %s on buddy port %u"), *PathStr, Port);
					OnComplete(MakeJsonResponse(403, TEXT("{\"ok\":false,\"error\":\"CHEAT_ACCESS_DISABLED\",\"hard_error\":true}")));
					return true;
				}

				TSharedPtr<FJsonObject> Body;
				if (bExpectJsonBody)
				{
					if (!ParseJsonBody(Request, Body))
					{
						OnComplete(MakeJsonResponse(400, TEXT("{\"ok\":false,\"error\":\"Invalid JSON body\"}")));
						return true;
					}
				}
				else
				{
					Body = QueryParamsToJson(Request);
				}
				AsyncTask(ENamedThreads::GameThread, [WeakRuntime, Handler, Body, OnComplete]()
				{
					UPARuntime* RT = WeakRuntime.Get();
					if (!RT)
					{
						OnComplete(MakeJsonResponse(503, TEXT("{\"ok\":false,\"error\":\"Runtime shutting down\"}")));
						return;
					}
					FPAWorldBridge Bridge(RT);
					const FPAResponse Resp = Handler(Bridge, Body);
					OnComplete(MakeJsonResponse(Resp.StatusCode, Resp.JsonBody));
				});
				return true;
			});
		RouteHandles.Add(Router->BindRoute(FHttpPath(Path), Verb, ReqHandler));
	};

	auto BindCheatBlocked = [this](const TCHAR* Path, EHttpServerRequestVerbs Verb)
	{
		const FString PathStr(Path);
		RouteHandles.Add(Router->BindRoute(FHttpPath(Path), Verb, FHttpRequestHandler::CreateLambda(
			[PathStr, Port = Port](const FHttpServerRequest&, const FHttpResultCallback& OnComplete) -> bool
			{
				UE_LOG(LogTemp, Error, TEXT("[PioneerAutopilot] CHEAT_ACCESS_DISABLED: blocked request to %s on port %u"), *PathStr, Port);
				OnComplete(MakeJsonResponse(403, TEXT("{\"ok\":false,\"error\":\"CHEAT_ACCESS_DISABLED\",\"hard_error\":true}")));
				return true;
			})));
	};

	// Read-only & control routes
	Bind(TEXT("/api/health"), EHttpServerRequestVerbs::VERB_GET, [](FPAWorldBridge& B, const TSharedPtr<FJsonObject>&) { return B.Health(); }, false);
	Bind(TEXT("/api/state"), EHttpServerRequestVerbs::VERB_GET, [](FPAWorldBridge& B, const TSharedPtr<FJsonObject>& Query)
	{
		FString Peek;
		const bool bPeek = Query.IsValid() && Query->TryGetStringField(TEXT("peek"), Peek) && (Peek == TEXT("1") || Peek.Equals(TEXT("true"), ESearchCase::IgnoreCase));
		return B.BuildState(bPeek);
	}, false);
	Bind(TEXT("/api/chat"), EHttpServerRequestVerbs::VERB_POST, [](FPAWorldBridge& B, const TSharedPtr<FJsonObject>& Body) { return B.PostChat(Body); }, true);
	Bind(TEXT("/api/command"), EHttpServerRequestVerbs::VERB_POST, [](FPAWorldBridge& B, const TSharedPtr<FJsonObject>& Body) { return B.QueueCommand(Body); }, true);
	Bind(TEXT("/api/autopilot"), EHttpServerRequestVerbs::VERB_POST, [](FPAWorldBridge& B, const TSharedPtr<FJsonObject>& Body) { return B.Autopilot(Body); }, true);

	// Physical human-like action routes
	Bind(TEXT("/api/physical/look"), EHttpServerRequestVerbs::VERB_POST, [](FPAWorldBridge& B, const TSharedPtr<FJsonObject>& Body) { return B.PhysicalLook(Body); }, true);
	Bind(TEXT("/api/physical/mine"), EHttpServerRequestVerbs::VERB_POST, [](FPAWorldBridge& B, const TSharedPtr<FJsonObject>& Body) { return B.Mine(Body); }, true);
	Bind(TEXT("/api/physical/interact"), EHttpServerRequestVerbs::VERB_POST, [](FPAWorldBridge& B, const TSharedPtr<FJsonObject>& Body) { return B.PhysicalInteract(Body); }, true);
	Bind(TEXT("/api/physical/craft"), EHttpServerRequestVerbs::VERB_POST, [](FPAWorldBridge& B, const TSharedPtr<FJsonObject>& Body) { return B.Craft(Body); }, true);
	Bind(TEXT("/api/physical/hub"), EHttpServerRequestVerbs::VERB_POST, [](FPAWorldBridge& B, const TSharedPtr<FJsonObject>& Body) { return B.Milestone(Body); }, true);
	Bind(TEXT("/api/physical/build"), EHttpServerRequestVerbs::VERB_POST, [](FPAWorldBridge& B, const TSharedPtr<FJsonObject>& Body) { return B.BuildPlace(Body); }, true);
	Bind(TEXT("/api/physical/dismantle"), EHttpServerRequestVerbs::VERB_POST, [](FPAWorldBridge& B, const TSharedPtr<FJsonObject>& Body) { return B.Dismantle(Body); }, true);
	Bind(TEXT("/api/physical/conveyor"), EHttpServerRequestVerbs::VERB_POST, [](FPAWorldBridge& B, const TSharedPtr<FJsonObject>& Body) { return B.BuildConveyor(Body); }, true);
	Bind(TEXT("/api/physical/wire"), EHttpServerRequestVerbs::VERB_POST, [](FPAWorldBridge& B, const TSharedPtr<FJsonObject>& Body) { return B.BuildWire(Body); }, true);

	// Legacy action routes (enforce the exact same physical human-like rules — no cheating)
	Bind(TEXT("/api/action/move"), EHttpServerRequestVerbs::VERB_POST, [](FPAWorldBridge& B, const TSharedPtr<FJsonObject>& Body) { return B.Move(Body); }, true);
	Bind(TEXT("/api/action/mine"), EHttpServerRequestVerbs::VERB_POST, [](FPAWorldBridge& B, const TSharedPtr<FJsonObject>& Body) { return B.Mine(Body); }, true);
	Bind(TEXT("/api/action/craft"), EHttpServerRequestVerbs::VERB_POST, [](FPAWorldBridge& B, const TSharedPtr<FJsonObject>& Body) { return B.Craft(Body); }, true);
	Bind(TEXT("/api/action/build"), EHttpServerRequestVerbs::VERB_POST, [](FPAWorldBridge& B, const TSharedPtr<FJsonObject>& Body) { return B.Build(Body); }, true);
	Bind(TEXT("/api/action/dismantle"), EHttpServerRequestVerbs::VERB_POST, [](FPAWorldBridge& B, const TSharedPtr<FJsonObject>& Body) { return B.Dismantle(Body); }, true);
	Bind(TEXT("/api/action/milestone"), EHttpServerRequestVerbs::VERB_POST, [](FPAWorldBridge& B, const TSharedPtr<FJsonObject>& Body) { return B.Milestone(Body); }, true);

	// v2 factory inspection & physical construction routes
	Bind(TEXT("/api/recipes"), EHttpServerRequestVerbs::VERB_GET, [](FPAWorldBridge& B, const TSharedPtr<FJsonObject>& Body) { return B.GetRecipes(Body); }, false);
	Bind(TEXT("/api/world/nodes"), EHttpServerRequestVerbs::VERB_GET, [](FPAWorldBridge& B, const TSharedPtr<FJsonObject>& Body) { return B.GetWorldNodes(Body); }, false);
	Bind(TEXT("/api/factory/layout"), EHttpServerRequestVerbs::VERB_GET, [](FPAWorldBridge& B, const TSharedPtr<FJsonObject>& Body) { return B.GetFactoryLayout(Body); }, false);
	Bind(TEXT("/api/build/place"), EHttpServerRequestVerbs::VERB_POST, [](FPAWorldBridge& B, const TSharedPtr<FJsonObject>& Body) { return B.BuildPlace(Body); }, true);
	Bind(TEXT("/api/build/recipe"), EHttpServerRequestVerbs::VERB_POST, [](FPAWorldBridge& B, const TSharedPtr<FJsonObject>& Body) { return B.BuildSetRecipe(Body); }, true);
	Bind(TEXT("/api/build/conveyor"), EHttpServerRequestVerbs::VERB_POST, [](FPAWorldBridge& B, const TSharedPtr<FJsonObject>& Body) { return B.BuildConveyor(Body); }, true);
	Bind(TEXT("/api/build/wire"), EHttpServerRequestVerbs::VERB_POST, [](FPAWorldBridge& B, const TSharedPtr<FJsonObject>& Body) { return B.BuildWire(Body); }, true);
	// Collection target HUD overlay & native InputKey routes
	Bind(TEXT("/api/collection_target"), EHttpServerRequestVerbs::VERB_GET, [](FPAWorldBridge& B, const TSharedPtr<FJsonObject>&) { return B.GetCollectionTarget(); }, false);
	Bind(TEXT("/api/collection_target"), EHttpServerRequestVerbs::VERB_POST, [](FPAWorldBridge& B, const TSharedPtr<FJsonObject>& Body) { return B.PostCollectionTarget(Body); }, true);
	Bind(TEXT("/api/input/key"), EHttpServerRequestVerbs::VERB_POST, [](FPAWorldBridge& B, const TSharedPtr<FJsonObject>& Body) { return B.InputKey(Body); }, true);
	// Respawn the pioneer through Satisfactory's own respawn flow (game thread, like every route)
	Bind(TEXT("/api/respawn"), EHttpServerRequestVerbs::VERB_POST, [](FPAWorldBridge& B, const TSharedPtr<FJsonObject>& Body) { return B.Respawn(Body); }, true);
	// Reload a save by name (death recovery reloads the "zero" checkpoint instead of respawning)
	Bind(TEXT("/api/load"), EHttpServerRequestVerbs::VERB_POST, [](FPAWorldBridge& B, const TSharedPtr<FJsonObject>& Body) { return B.LoadSave(Body); }, true);
	// Hand-slot equip: put an inventory item into the pioneer's hand (ES_ARMS) so Left Click uses it
	Bind(TEXT("/api/physical/equip_hand"), EHttpServerRequestVerbs::VERB_POST, [](FPAWorldBridge& B, const TSharedPtr<FJsonObject>& Body) { return B.EquipHand(Body); }, true);

	// Hard errors (HTTP 403) instead of a silent 404 for cheat/console/transfer endpoints.
	for (const TCHAR* CheatPath : CheatBlockedPaths)
	{
		BindCheatBlocked(CheatPath, EHttpServerRequestVerbs::VERB_GET);
		BindCheatBlocked(CheatPath, EHttpServerRequestVerbs::VERB_POST);
	}

}
