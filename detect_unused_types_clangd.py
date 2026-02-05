#!/usr/bin/env python3
"""
Dead Type Detector using clangd LSP

Uses clangd's "find references" feature (same as IDE right-click -> Find All References)
to detect unused classes, structs, and enums.
"""

import sys
# Unbuffered output for progress monitoring
sys.stdout.reconfigure(line_buffering=True)

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional


class ClangdClient:
    """Simple synchronous LSP client for clangd."""
    
    def __init__(self, compile_commands_dir: str, clangd_path: str = "clangd"):
        self.clangd_path = clangd_path
        self.compile_commands_dir = compile_commands_dir
        self.process: Optional[subprocess.Popen] = None
        self.request_id = 0
        
    def start(self):
        """Start the clangd process."""
        self.process = subprocess.Popen(
            [
                self.clangd_path,
                f"--compile-commands-dir={self.compile_commands_dir}",
                "--background-index=false",
                "--clang-tidy=false",
                "--log=error",
                "-j=4",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self._initialize()
        
    def stop(self):
        """Stop the clangd process."""
        if self.process:
            try:
                self._send_notification("shutdown", {})
                self._send_notification("exit", {})
            except:
                pass
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except:
                self.process.kill()
                
    def _read_message(self):
        """Read a single LSP message from stdout."""
        header = b""
        while b"\r\n\r\n" not in header:
            byte = self.process.stdout.read(1)
            if not byte:
                raise EOFError("clangd process closed")
            header += byte
            
        match = re.search(rb"Content-Length: (\d+)", header)
        if not match:
            raise ValueError(f"Invalid header: {header}")
            
        content_length = int(match.group(1))
        content = self.process.stdout.read(content_length)
        return json.loads(content.decode("utf-8"))
        
    def _send_request(self, method: str, params: dict) -> dict:
        """Send an LSP request and wait for response."""
        self.request_id += 1
        rid = self.request_id
        
        message = {
            "jsonrpc": "2.0",
            "id": rid,
            "method": method,
            "params": params,
        }
        
        content = json.dumps(message)
        header = f"Content-Length: {len(content)}\r\n\r\n"
        
        self.process.stdin.write(header.encode("utf-8"))
        self.process.stdin.write(content.encode("utf-8"))
        self.process.stdin.flush()
        
        # Read messages until we get the response with matching id
        while True:
            msg = self._read_message()
            if "id" in msg and msg["id"] == rid:
                return msg
        
    def _send_notification(self, method: str, params: dict):
        """Send an LSP notification (no response expected)."""
        message = {
            "jsonrpc": "2.0",
            "method": method,
            "params": params,
        }
        
        content = json.dumps(message)
        header = f"Content-Length: {len(content)}\r\n\r\n"
        
        self.process.stdin.write(header.encode("utf-8"))
        self.process.stdin.write(content.encode("utf-8"))
        self.process.stdin.flush()
        
    def _initialize(self):
        """Send LSP initialize request."""
        params = {
            "processId": os.getpid(),
            "capabilities": {
                "textDocument": {
                    "documentSymbol": {
                        "hierarchicalDocumentSymbolSupport": True,
                    },
                    "references": {},
                },
            },
            "rootUri": f"file://{self.compile_commands_dir}",
        }
        
        self._send_request("initialize", params)
        self._send_notification("initialized", {})
        
    def open_file(self, filepath: str):
        """Open a file in the LSP server."""
        with open(filepath, "r") as f:
            content = f.read()
            
        self._send_notification("textDocument/didOpen", {
            "textDocument": {
                "uri": f"file://{filepath}",
                "languageId": "cpp",
                "version": 1,
                "text": content,
            }
        })
        # Give clangd a moment to parse the file
        time.sleep(0.1)
        
    def get_document_symbols(self, filepath: str) -> list:
        """Get all symbols in a document."""
        response = self._send_request("textDocument/documentSymbol", {
            "textDocument": {"uri": f"file://{filepath}"}
        })
        return response.get("result", []) or []
        
    def find_references(self, filepath: str, line: int, character: int) -> list:
        """Find all references to the symbol at the given position."""
        response = self._send_request("textDocument/references", {
            "textDocument": {"uri": f"file://{filepath}"},
            "position": {"line": line, "character": character},
            "context": {"includeDeclaration": False},
        })
        return response.get("result", []) or []


# LSP Symbol Kinds for types
TYPE_SYMBOL_KINDS = {
    5,   # Class
    23,  # Struct  
    10,  # Enum
}


def collect_files_from_compile_commands(compile_commands_dir: str, include_pattern: Optional[str] = None, exclude_pattern: Optional[str] = None) -> list:
    """Get list of source files from compile_commands.json."""
    cc_path = os.path.join(compile_commands_dir, "compile_commands.json")
    with open(cc_path) as f:
        commands = json.load(f)
    
    files = []
    seen = set()
    for cmd in commands:
        filepath = cmd.get("file", "")
        if filepath in seen:
            continue
        seen.add(filepath)
        
        # Apply include filter
        if include_pattern and not re.search(include_pattern, filepath):
            continue
        
        # Apply exclude filter
        if exclude_pattern and re.search(exclude_pattern, filepath):
            continue
            
        if os.path.exists(filepath):
            files.append(filepath)
            
    return files


def extract_types_from_symbols(symbols: list, filepath: str) -> list:
    """Recursively extract type definitions from document symbols."""
    types = []
    stack = list(symbols)
    
    while stack:
        sym = stack.pop()
        kind = sym.get("kind")
        
        if kind in TYPE_SYMBOL_KINDS:
            sel_range = sym.get("selectionRange", {})
            start = sel_range.get("start", {})
            types.append({
                "name": sym.get("name"),
                "kind": kind,
                "filepath": filepath,
                "line": start.get("line", 0),
                "character": start.get("character", 0),
            })
        
        # Add children to stack
        children = sym.get("children", [])
        stack.extend(children)
            
    return types


def collect_type_definitions(client: ClangdClient, compile_commands_dir: str, 
                            include_pattern: Optional[str] = None, exclude_pattern: Optional[str] = None,
                            verbose: bool = False) -> list:
    """Collect all type definitions by scanning source files."""
    print("Collecting source files from compile_commands.json...")
    files = collect_files_from_compile_commands(compile_commands_dir, include_pattern, exclude_pattern)
    print(f"Found {len(files)} source files matching filter")
    
    if not files:
        return []
    
    print("Extracting type definitions from files...")
    all_types = []
    
    for i, filepath in enumerate(files):
        if verbose:
            print(f"[{i+1}/{len(files)}] Scanning {filepath}")
        
        try:
            # Open file in clangd
            client.open_file(filepath)
            
            # Get document symbols
            symbols = client.get_document_symbols(filepath)
            
            # Extract type definitions
            types = extract_types_from_symbols(symbols, filepath)
            all_types.extend(types)
            
            if verbose and types:
                print(f"  Found {len(types)} types")
                
        except Exception as e:
            if verbose:
                print(f"  Error: {e}")
            continue
    
    print(f"Found {len(all_types)} total type definitions")
    return all_types


def find_unused_types(client: ClangdClient, type_symbols: list, verbose: bool = False) -> list:
    """Find types with no references."""
    unused = []
    
    for i, sym in enumerate(type_symbols):
        filepath = sym["filepath"]
        line = sym["line"]
        char = sym["character"]
        name = sym["name"]
        
        if verbose:
            print(f"[{i+1}/{len(type_symbols)}] Checking {name} at {filepath}:{line+1}")
        
        # Ensure file is open
        try:
            client.open_file(filepath)
        except FileNotFoundError:
            if verbose:
                print(f"  File not found, skipping")
            continue
            
        # Find references
        try:
            refs = client.find_references(filepath, line, char)
        except Exception as e:
            if verbose:
                print(f"  Error: {e}")
            continue
            
        if not refs:
            unused.append(sym)
            if verbose:
                print(f"  -> UNUSED (0 references)")
        elif verbose:
            print(f"  -> {len(refs)} references found")
            
    return unused


def main():
    parser = argparse.ArgumentParser(
        description="Detect unused C++ types using clangd LSP"
    )
    parser.add_argument(
        "--compile-commands-dir",
        required=True,
        help="Directory containing compile_commands.json",
    )
    parser.add_argument(
        "--include",
        help="Regex pattern to filter which files to analyze",
    )
    parser.add_argument(
        "--exclude",
        help="Regex pattern to exclude files (e.g., '\\.pb\\.cc$' for protobuf)",
    )
    parser.add_argument(
        "--clangd",
        default="clangd",
        help="Path to clangd executable",
    )
    parser.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="Verbose output",
    )
    
    args = parser.parse_args()
    
    compile_commands_dir = os.path.abspath(args.compile_commands_dir)
    
    if not os.path.exists(os.path.join(compile_commands_dir, "compile_commands.json")):
        print(f"Error: compile_commands.json not found in {compile_commands_dir}")
        sys.exit(1)
        
    print(f"Starting clangd LSP client...")
    client = ClangdClient(compile_commands_dir, args.clangd)
    
    try:
        client.start()
        print("clangd started successfully")
        
        # Collect type definitions
        type_symbols = collect_type_definitions(client, compile_commands_dir, args.include, args.exclude, args.verbose)
        
        if not type_symbols:
            print("No type definitions found matching the filter")
            return
            
        # Find unused types
        print(f"\nChecking {len(type_symbols)} types for references...")
        unused = find_unused_types(client, type_symbols, args.verbose)
        
        # Report
        print("\n" + "=" * 80)
        print("UNUSED TYPES REPORT")
        print("=" * 80)
        print(f"Total unused types found: {len(unused)}\n")
        
        if unused:
            # Group by file
            by_file = {}
            for sym in unused:
                fp = sym["filepath"]
                if fp not in by_file:
                    by_file[fp] = []
                by_file[fp].append(sym)
                
            for filepath in sorted(by_file.keys()):
                print(f"\n{filepath}")
                print("-" * len(filepath))
                for sym in sorted(by_file[filepath], key=lambda x: x["line"]):
                    kind_name = {5: "class", 23: "struct", 10: "enum"}.get(sym["kind"], "type")
                    print(f"  Line {sym['line']+1}: {kind_name} {sym['name']}")
                    
    finally:
        client.stop()


if __name__ == "__main__":
    main()
