// compare-templates reads two copies of a chart's templates with Go's own template parser, the one helm uses, and says whether
// they are the same templates: the same named templates with the same tree of texts, actions and conditions. The parser drops
// comments after it has applied their trim markers, so two copies that differ only in the words of a comment are equal, and a
// lost trim marker, a lost line or a changed action is not. Equal trees render the same bytes for EVERY values file and every
// cluster, which no number of renders can show. The number of lines per file has to be equal too: error messages name lines.
//
// usage: compare-templates SOURCE_TEMPLATES_DIR PACKAGED_TEMPLATES_DIR
// exit 0 the same, 1 different (each difference named), 2 could not compare
package main

import (
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"text/template/parse"
)

type file struct {
	trees map[string]string
	lines int
}

func read(dir string) (map[string]file, error) {
	out := map[string]file{}
	err := filepath.WalkDir(dir, func(p string, d fs.DirEntry, err error) error {
		if err != nil || d.IsDir() {
			return err
		}
		b, err := os.ReadFile(p)
		if err != nil {
			return err
		}
		rel, err := filepath.Rel(dir, p)
		if err != nil {
			return err
		}
		t := parse.New("(file)")
		t.Mode = parse.SkipFuncCheck
		set := map[string]*parse.Tree{}
		if _, err := t.Parse(string(b), "", "", set); err != nil {
			return fmt.Errorf("%s: %w", rel, err)
		}
		f := file{trees: map[string]string{}, lines: strings.Count(string(b), "\n")}
		for name, tree := range set {
			f.trees[name] = dump(tree.Root)
		}
		out[rel] = f
		return nil
	})
	return out, err
}

// dump writes a tree with every text quoted and marked, so a text can never look like an action.
func dump(n parse.Node) string {
	var b strings.Builder
	var list func(l *parse.ListNode)
	branch := func(kind string, n *parse.BranchNode) {
		fmt.Fprintf(&b, "%s(%s){", kind, n.Pipe)
		list(n.List)
		b.WriteString("}else{")
		list(n.ElseList)
		b.WriteString("}\n")
	}
	list = func(l *parse.ListNode) {
		if l == nil {
			return
		}
		for _, x := range l.Nodes {
			switch v := x.(type) {
			case *parse.TextNode:
				fmt.Fprintf(&b, "text %q\n", v.Text)
			case *parse.IfNode:
				branch("if", &v.BranchNode)
			case *parse.RangeNode:
				branch("range", &v.BranchNode)
			case *parse.WithNode:
				branch("with", &v.BranchNode)
			default:
				fmt.Fprintf(&b, "node %d %q\n", x.Type(), x.String())
			}
		}
	}
	list(n.(*parse.ListNode))
	return b.String()
}

func main() {
	if len(os.Args) != 3 {
		fmt.Fprintln(os.Stderr, "usage: compare-templates SOURCE_TEMPLATES_DIR PACKAGED_TEMPLATES_DIR")
		os.Exit(2)
	}
	src, err := read(os.Args[1])
	if err != nil {
		fmt.Println("::error::compare-templates: source:", err)
		os.Exit(2)
	}
	dst, err := read(os.Args[2])
	if err != nil {
		fmt.Println("::error::compare-templates: packaged:", err)
		os.Exit(1)
	}
	names := map[string]bool{}
	for k := range src {
		names[k] = true
	}
	for k := range dst {
		names[k] = true
	}
	order := make([]string, 0, len(names))
	for k := range names {
		order = append(order, k)
	}
	sort.Strings(order)
	bad, trees := 0, 0
	for _, k := range order {
		a, okA := src[k]
		b, okB := dst[k]
		if !okA || !okB {
			fmt.Printf("::error::compare-templates: %s is only in one of the two copies\n", k)
			bad++
			continue
		}
		if a.lines != b.lines {
			fmt.Printf("::error::compare-templates: %s has %d lines in the source and %d in the package\n", k, a.lines, b.lines)
			bad++
		}
		for name, tree := range a.trees {
			trees++
			if other, ok := b.trees[name]; !ok || other != tree {
				fmt.Printf("::error::compare-templates: %s: template %q is not the same\n", k, name)
				bad++
			}
		}
		if len(a.trees) != len(b.trees) {
			fmt.Printf("::error::compare-templates: %s: %d named templates in the source, %d in the package\n", k, len(a.trees), len(b.trees))
			bad++
		}
	}
	fmt.Printf("compare-templates: %d file(s), %d template(s), %d difference(s)\n", len(order), trees, bad)
	if len(order) == 0 {
		fmt.Println("::error::compare-templates: nothing to compare")
		os.Exit(2)
	}
	if bad > 0 {
		os.Exit(1)
	}
}
