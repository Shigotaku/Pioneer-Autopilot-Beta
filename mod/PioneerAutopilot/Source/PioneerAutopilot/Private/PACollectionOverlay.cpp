// Copyright (c) 2026 Sora Shigotaku. MIT License.
#include "PACollectionOverlay.h"

#include "PARuntime.h"
#include "Engine/World.h"
#include "Framework/Application/SlateApplication.h"
#include "GameFramework/PlayerController.h"
#include "Styling/CoreStyle.h"
#include "Widgets/Input/SButton.h"
#include "Widgets/Input/SEditableTextBox.h"
#include "Widgets/Layout/SBorder.h"
#include "Widgets/Layout/SBox.h"
#include "Widgets/Layout/SSpacer.h"
#include "Widgets/Notifications/SProgressBar.h"
#include "Widgets/SBoxPanel.h"
#include "Widgets/SOverlay.h"
#include "Widgets/Text/STextBlock.h"

void SPACollectionOverlay::Construct(const FArguments& InArgs)
{
	Runtime = InArgs._Runtime;
	World = InArgs._World;
	SetVisibility(EVisibility::SelfHitTestInvisible);

	const FSlateBrush* WhiteBrush = FCoreStyle::Get().GetBrush(TEXT("WhiteBrush"));
	FSlateFontInfo BoldFont = FCoreStyle::GetDefaultFontStyle("Bold", 11);
	FSlateFontInfo SmallBoldFont = FCoreStyle::GetDefaultFontStyle("Bold", 9);
	FSlateFontInfo RegularFont = FCoreStyle::GetDefaultFontStyle("Regular", 11);

	ChildSlot
	[
		SNew(SOverlay)
		.Visibility(EVisibility::SelfHitTestInvisible)
		+ SOverlay::Slot()
		.HAlign(HAlign_Center)
		.VAlign(VAlign_Top)
		.Padding(FMargin(0.0f, 58.0f, 0.0f, 0.0f))
		[
			// Outer amber accent border
			SNew(SBorder)
			.Visibility(EVisibility::Visible)
			.BorderImage(WhiteBrush)
			.BorderBackgroundColor(FLinearColor(0.95f, 0.55f, 0.12f, 0.85f))
			.Padding(FMargin(1.5f))
			[
				// Inner dark-translucent card
				SNew(SBorder)
				.BorderImage(WhiteBrush)
				.BorderBackgroundColor(FLinearColor(0.05f, 0.07f, 0.10f, 0.84f))
				.Padding(FMargin(10.0f, 6.0f, 10.0f, 6.0f))
				[
					SNew(SBox)
					.MinDesiredWidth(300.0f)
					[
						SNew(SVerticalBox)
						// Top row: badge + resource name + collected / [editable target]
						+ SVerticalBox::Slot()
						.AutoHeight()
						[
							SNew(SHorizontalBox)
							// Compact status badge
							+ SHorizontalBox::Slot()
							.AutoWidth()
							.VAlign(VAlign_Center)
							.Padding(FMargin(0.0f, 0.0f, 8.0f, 0.0f))
							[
								SNew(SBorder)
								.BorderImage(WhiteBrush)
								.BorderBackgroundColor(this, &SPACollectionOverlay::GetStatusBadgeColor)
								.Padding(FMargin(5.0f, 1.5f, 5.0f, 1.5f))
								[
									SNew(STextBlock)
									.Text(this, &SPACollectionOverlay::GetStatusBadgeText)
									.Font(SmallBoldFont)
									.ColorAndOpacity(FLinearColor(0.04f, 0.05f, 0.07f, 1.0f))
								]
							]
							// Resource name
							+ SHorizontalBox::Slot()
							.AutoWidth()
							.VAlign(VAlign_Center)
							[
								SNew(STextBlock)
								.Text(this, &SPACollectionOverlay::GetResourceText)
								.Font(BoldFont)
								.ColorAndOpacity(FLinearColor(0.96f, 0.97f, 0.98f, 1.0f))
							]
							+ SHorizontalBox::Slot()
							.FillWidth(1.0f)
							[
								SNew(SSpacer)
								.Size(FVector2D(12.0f, 1.0f))
							]
							// Collected count
							+ SHorizontalBox::Slot()
							.AutoWidth()
							.VAlign(VAlign_Center)
							.Padding(FMargin(0.0f, 0.0f, 4.0f, 0.0f))
							[
								SNew(STextBlock)
								.Text(this, &SPACollectionOverlay::GetCollectedText)
								.Font(RegularFont)
								.ColorAndOpacity(FLinearColor(0.82f, 0.86f, 0.90f, 1.0f))
							]
							// Editable target input box
							+ SHorizontalBox::Slot()
							.AutoWidth()
							.VAlign(VAlign_Center)
							[
								SNew(SBox)
								.WidthOverride(64.0f)
								[
									SAssignNew(TargetTextBox, SEditableTextBox)
									.Text(this, &SPACollectionOverlay::GetTargetText)
									.Font(BoldFont)
									.Justification(ETextJustify::Center)
									.SelectAllTextWhenFocused(true)
									.ClearKeyboardFocusOnCommit(true)
									.RevertTextOnEscape(true)
									.BackgroundColor(FLinearColor(0.12f, 0.16f, 0.22f, 0.95f))
									.ForegroundColor(FLinearColor(1.0f, 0.92f, 0.75f, 1.0f))
									.OnTextCommitted(this, &SPACollectionOverlay::HandleTargetTextCommitted)
								]
							]
							// Compact clickable Edit button
							+ SHorizontalBox::Slot()
							.AutoWidth()
							.VAlign(VAlign_Center)
							.Padding(FMargin(4.0f, 0.0f, 0.0f, 0.0f))
							[
								SNew(SButton)
								.ButtonColorAndOpacity(FLinearColor(0.20f, 0.25f, 0.32f, 0.90f))
								.ContentPadding(FMargin(5.0f, 1.0f))
								.OnClicked(this, &SPACollectionOverlay::HandleEditButtonClicked)
								[
									SNew(STextBlock)
									.Text(FText::FromString(TEXT("Edit")))
									.Font(SmallBoldFont)
									.ColorAndOpacity(FLinearColor(0.95f, 0.95f, 0.95f, 1.0f))
								]
							]
						]
						// Bottom row: progress bar
						+ SVerticalBox::Slot()
						.AutoHeight()
						.Padding(FMargin(0.0f, 5.0f, 0.0f, 0.0f))
						[
							SNew(SBox)
							.HeightOverride(6.0f)
							[
								SNew(SProgressBar)
								.Percent(this, &SPACollectionOverlay::GetProgressPercent)
								.FillColorAndOpacity(FLinearColor(0.95f, 0.55f, 0.12f, 1.0f))
							]
						]
					]
				]
			]
		]
	];
}

APlayerController* SPACollectionOverlay::GetLocalPlayerController() const
{
	UWorld* W = World.Get();
	if (!W)
	{
		return nullptr;
	}
	for (FConstPlayerControllerIterator It = W->GetPlayerControllerIterator(); It; ++It)
	{
		APlayerController* PC = It->Get();
		if (PC && PC->IsLocalController())
		{
			return PC;
		}
	}
	return nullptr;
}

void SPACollectionOverlay::BeginEditing()
{
	if (!TargetTextBox.IsValid())
	{
		return;
	}
	bIsEditing = true;
	if (APlayerController* PC = GetLocalPlayerController())
	{
		if (!PC->bShowMouseCursor)
		{
			bWeEnabledCursor = true;
			PC->SetShowMouseCursor(true);
		}
		FInputModeGameAndUI Mode;
		Mode.SetWidgetToFocus(TargetTextBox);
		Mode.SetLockMouseToViewportBehavior(EMouseLockMode::DoNotLock);
		PC->SetInputMode(Mode);
	}
	if (FSlateApplication::IsInitialized())
	{
		FSlateApplication::Get().SetKeyboardFocus(TargetTextBox, EFocusCause::SetDirectly);
	}
}

void SPACollectionOverlay::RestoreGameInput()
{
	bIsEditing = false;
	if (APlayerController* PC = GetLocalPlayerController())
	{
		if (bWeEnabledCursor)
		{
			PC->SetShowMouseCursor(false);
			bWeEnabledCursor = false;
			FInputModeGameOnly GameMode;
			PC->SetInputMode(GameMode);
		}
	}
	if (FSlateApplication::IsInitialized())
	{
		FSlateApplication::Get().SetAllUserFocusToGameViewport();
	}
}

FReply SPACollectionOverlay::HandleEditButtonClicked()
{
	BeginEditing();
	return FReply::Handled();
}

void SPACollectionOverlay::HandleTargetTextCommitted(const FText& NewText, ETextCommit::Type CommitType)
{
	if (CommitType == ETextCommit::OnEnter || CommitType == ETextCommit::OnUserMovedFocus)
	{
		const FString Str = NewText.ToString().TrimStartAndEnd();
		if (Str.IsNumeric())
		{
			const int32 Parsed = FCString::Atoi(*Str);
			if (Parsed > 0)
			{
				if (UPARuntime* RT = Runtime.Get())
				{
					RT->SetCollectionTargetFromHUD(Parsed);
				}
			}
		}
	}
	RestoreGameInput();
}

FText SPACollectionOverlay::GetResourceText() const
{
	if (const UPARuntime* RT = Runtime.Get())
	{
		return FText::FromString(RT->CollectionTarget.Resource.IsEmpty() ? TEXT("Collection Target") : RT->CollectionTarget.Resource);
	}
	return FText::FromString(TEXT("Collection Target"));
}

FText SPACollectionOverlay::GetCollectedText() const
{
	if (const UPARuntime* RT = Runtime.Get())
	{
		return FText::FromString(FString::Printf(TEXT("%d /"), RT->CollectionTarget.Collected));
	}
	return FText::FromString(TEXT("0 /"));
}

FText SPACollectionOverlay::GetTargetText() const
{
	if (const UPARuntime* RT = Runtime.Get())
	{
		return FText::AsNumber(RT->CollectionTarget.Target);
	}
	return FText::FromString(TEXT("200"));
}

TOptional<float> SPACollectionOverlay::GetProgressPercent() const
{
	if (const UPARuntime* RT = Runtime.Get())
	{
		const float Denom = FMath::Max(1.0f, static_cast<float>(RT->CollectionTarget.Target));
		return FMath::Clamp(static_cast<float>(RT->CollectionTarget.Collected) / Denom, 0.0f, 1.0f);
	}
	return 0.0f;
}

FSlateColor SPACollectionOverlay::GetStatusBadgeColor() const
{
	if (const UPARuntime* RT = Runtime.Get())
	{
		if (RT->bAutopilotPaused)
		{
			return FSlateColor(FLinearColor(0.55f, 0.60f, 0.68f, 0.95f));
		}
		return FSlateColor(FLinearColor(0.95f, 0.55f, 0.12f, 0.95f));
	}
	return FSlateColor(FLinearColor(0.55f, 0.60f, 0.68f, 0.95f));
}

FText SPACollectionOverlay::GetStatusBadgeText() const
{
	if (const UPARuntime* RT = Runtime.Get())
	{
		return FText::FromString(RT->bAutopilotPaused ? TEXT("PAUSED") : TEXT("AI TARGET"));
	}
	return FText::FromString(TEXT("AI TARGET"));
}
