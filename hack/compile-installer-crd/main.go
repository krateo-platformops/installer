// Command compile-installer-crd compiles the installer's values schema into its CRD the way
// core-provider does, and fails when the generator refuses it.
//
// WHY. check-cel-cost-shape.py and the other gates read the schema as data. None of them runs the
// generator, and the generator is the one that decides: core-provider hands the schema to
// plumbing's crdgen, which validates its own output with the apiserver's CRD validation (CEL
// compilation and cost estimate included) and returns an error that makes the whole Installer
// definition Synced=False. A rule that reads a field missing from the default object passed every
// gate and was refused by the generator.
//
// WHAT IT CALLS. crdgen.GenerateWithDiagnostics with the same Options core-provider builds in
// internal/tools/crd/generation.generateCRD (group, managed, categories, the static status schema,
// and the chart's values.yaml as ValuesDefaults, which is what makes generated rules be evaluated
// against the CR merged with values.yaml). The version of plumbing in go.mod is the one the pinned
// core-provider uses; .github/scripts/check-compile-installer-crd.py refuses when they differ.
//
// Usage: compile-installer-crd -schema FILE -values FILE -status FILE [-out FILE]
// Exit 0 when the generator returns a manifest, 1 when it returns an error, 2 on bad input.
package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"sort"

	"github.com/krateo-platformops/plumbing/crdgen"
	"sigs.k8s.io/yaml"
)

func main() {
	schemaPath := flag.String("schema", "", "the values.schema.json AS SHIPPED (after the release strip)")
	valuesPath := flag.String("values", "", "the chart's values.yaml")
	statusPath := flag.String("status", "", "core-provider's static status schema")
	outPath := flag.String("out", "", "write the generated CRD here (optional)")
	flag.Parse()

	schema := mustRead(*schemaPath, "-schema")
	status := mustRead(*statusPath, "-status")
	rawValues := mustRead(*valuesPath, "-values")

	// core-provider: chart.ChartValues = yaml.YAMLToJSON, then json.Unmarshal into map[string]any
	j, err := yaml.YAMLToJSON(rawValues)
	if err != nil {
		fail(2, "parsing values.yaml: %v", err)
	}
	var values map[string]any
	if err := json.Unmarshal(j, &values); err != nil {
		fail(2, "decoding values.yaml: %v", err)
	}

	manifest, warnings, err := crdgen.GenerateWithDiagnostics(crdgen.Options{
		Group:          "composition.krateo.io",
		Version:        "v0-0-0-gate",
		Kind:           "Installer",
		Managed:        true,
		Categories:     []string{"compositions", "comps"},
		SpecSchema:     schema,
		StatusSchema:   status,
		ValuesDefaults: values,
	})
	if err != nil {
		fail(1, "the generator REFUSES the installer schema: %v", err)
	}
	kinds := map[string]int{}
	for _, w := range warnings {
		kinds[string(w.Kind)]++
	}
	var names []string
	for k := range kinds {
		names = append(names, k)
	}
	sort.Strings(names)
	fmt.Printf("compiled: %d bytes of CRD, %d warning(s)", len(manifest), len(warnings))
	for _, k := range names {
		fmt.Printf(" %s=%d", k, kinds[k])
	}
	fmt.Println()
	if *outPath != "" {
		if err := os.WriteFile(*outPath, manifest, 0o644); err != nil {
			fail(2, "writing %s: %v", *outPath, err)
		}
	}
}

func mustRead(path, flagName string) []byte {
	if path == "" {
		fail(2, "%s is required", flagName)
	}
	b, err := os.ReadFile(path)
	if err != nil {
		fail(2, "%v", err)
	}
	return b
}

func fail(code int, format string, a ...any) {
	fmt.Fprintf(os.Stderr, "::error::"+format+"\n", a...)
	os.Exit(code)
}
