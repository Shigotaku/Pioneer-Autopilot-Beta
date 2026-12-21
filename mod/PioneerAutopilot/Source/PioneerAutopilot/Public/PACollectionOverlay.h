// Copyright (c) 2026 Sora Shigotaku. MIT License.
#pragma once

#include "CoreMinimal.h"
#include "Widgets/SCompoundWidget.h"

class SEditableTextBox;
class UPARuntime;
class UWorld;

/**
 * Compact dark-translucent Slate HUD overlay mounted on GEngine->GameViewport.
 * Displays the current resource collection target, live collected count, progress bar,
 * and a clickable editable target box that updates UPARuntime::CollectionTarget live.
 */
class SPACollectionOverlay : public SCompoundWidget
{
public:
	SLATE_BEGIN_ARGS(SPACollectionOverlay) {}
		SLATE_ARGUMENT(TWeakObjectPtr<UPARuntime>, Runtime)
		SLATE_ARGUMENT(TWeakObjectPtr<UWorld>, World)
	SLATE_END_ARGS()

	void Construct(const FArguments& InArgs);

	/** Focus the editable target box and switch to Game+UI cursor input so the user can type immediately. */
	void BeginEditing();

private:
	FText GetResourceText() const;
	FText GetCollectedText() const;
	FText GetTargetText() const;
	TOptional<float> GetProgressPercent() const;
	FSlateColor GetStatusBadgeColor() const;
	FText GetStatusBadgeText() const;

	void HandleTargetTextCommitted(const FText& NewText, ETextCommit::Type CommitType);
	FReply HandleEditButtonClicked();
	void RestoreGameInput();
	class APlayerController* GetLocalPlayerController() const;

	TWeakObjectPtr<UPARuntime> Runtime;
	TWeakObjectPtr<UWorld> World;
	TSharedPtr<SEditableTextBox> TargetTextBox;
	bool bIsEditing = false;
	bool bWeEnabledCursor = false;
};
