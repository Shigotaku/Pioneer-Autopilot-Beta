// Copyright (c) 2026 Sora Shigotaku. MIT License.
using UnrealBuildTool;

public class PioneerAutopilot : ModuleRules
{
	public PioneerAutopilot(ReadOnlyTargetRules Target) : base(Target)
	{
		PCHUsage = PCHUsageMode.UseExplicitOrSharedPCHs;

		PublicDependencyModuleNames.AddRange(new string[]
		{
			"Core",
			"CoreUObject",
			"Engine",
			"InputCore",
			"Slate",
			"SlateCore",
			"HTTPServer",
			"Json",
			"JsonUtilities",
			"NavigationSystem",
			"AIModule",
			"FactoryGame",
			"SML"
		});
	}
}
