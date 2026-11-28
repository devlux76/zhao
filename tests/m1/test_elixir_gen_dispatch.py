"""GenServer / :gen_statem callback-dispatch synthesis (bug 7c53251).

Ground truth: neutral fixtures mirroring the verified runtime-dispatch shapes
(store.ex:19-54 API fns calling GenServer.call -> the module's own
handle_call/3 clauses; relay.ex:32-59 call/cast/stop + pipe; life.ex:64
:gen_statem.cast -> the module's handle_event/4 state-function callbacks).
Zhao must report the caller layer for those callbacks even though no static
call edge exists: the dispatch happens inside the GenServer/gen_statem
runtime.

Scope pins (docs/specs/elixir-pack.md §12):
- dispatch is synthesized only for the ENCLOSING module (receiver is
  __MODULE__ / same-module alias, or an opaque receiver in a module that
  carries the behaviour marker);
- a cross-module syntactic receiver stays an unresolved normal ref (no
  fabricated edge);
- a callback symbol that does not exist in the module gets NO synthetic ref
  (no diagnostics noise);
- handle_info/2 gets no synthetic callers: message senders are pid
  expressions with no static module attribution (honest empty).
"""

import pytest

from zhao.indexer import index_repo
from zhao.packs import get_pack
from zhao.packs.elixir_resolve import LOCAL_HOP
from zhao.read import activate_repo, impact, uses

# --- fixtures (neutral names, real dispatch shapes) --------------------------

STORE_EX = (
    b"defmodule Demo.Store do\n"
    b"  use GenServer\n"
    b"\n"
    b"  def start_link(opts) do\n"
    b"    name = Keyword.get(opts, :name, __MODULE__)\n"
    b"    GenServer.start_link(__MODULE__, opts, name: name)\n"
    b"  end\n"
    b"\n"
    b"  def query(server \\\\ __MODULE__, sql, params \\\\ []),\n"
    b"    do: GenServer.call(server, {:query, sql, params}, 150_000)\n"
    b"\n"
    b"  def write(server \\\\ __MODULE__, sql, params \\\\ []),\n"
    b"    do: GenServer.call(server, {:write, sql, params}, 150_000)\n"
    b"\n"
    b"  def transaction(server \\\\ __MODULE__, fun),\n"
    b"    do: GenServer.call(server, {:transaction, fun}, 150_000)\n"
    b"\n"
    b"  def migrate(server \\\\ __MODULE__), do: GenServer.call(server, :migrate, 150_000)\n"
    b"\n"
    b"  def backup(server \\\\ __MODULE__, dir), do: GenServer.call(server, {:backup, dir}, 600_000)\n"
    b"\n"
    b"  def init(_opts), do: {:ok, %{}}\n"
    b"\n"
    b"  def handle_call({:query, sql, _params}, _from, state) do\n"
    b"    {:reply, {:ok, sql}, state}\n"
    b"  end\n"
    b"\n"
    b"  def handle_call(msg, _from, state), do: {:reply, {:error, msg}, state}\n"
    b"end\n"
)

RELAY_EX = (
    b"defmodule Demo.Relay do\n"
    b"  use GenServer\n"
    b"\n"
    b"  def start_link(opts), do: GenServer.start_link(__MODULE__, opts, name: __MODULE__)\n"
    b"\n"
    b"  def connected?(server \\\\ __MODULE__) do\n"
    b"    GenServer.call(server, :connected?, 30_000)\n"
    b"  catch\n"
    b"    :exit, _ -> false\n"
    b"  end\n"
    b"\n"
    b"  def deliver(text, opts \\\\ []) do\n"
    b"    server = Keyword.get(opts, :server, __MODULE__)\n"
    b"    GenServer.call(server, {:deliver, text}, Keyword.get(opts, :timeout, 60_000))\n"
    b"  catch\n"
    b"    :exit, _ -> {:error, :down}\n"
    b"  end\n"
    b"\n"
    b"  def notify(server, msg), do: server |> GenServer.cast({:notify, msg})\n"
    b"\n"
    b"  def shutdown(server \\\\ __MODULE__, reason), do: GenServer.stop(server, reason)\n"
    b"\n"
    b"  def init(_), do: {:ok, %{}}\n"
    b"  def handle_call(_msg, _from, s), do: {:reply, :ok, s}\n"
    b"  def handle_cast(_msg, s), do: {:noreply, s}\n"
    b"  def terminate(_reason, _s), do: :ok\n"
    b"end\n"
)

LIFE_EX = (
    b"defmodule Demo.Life do\n"
    b"  @behaviour :gen_statem\n"
    b"\n"
    b"  def start_link(opts),\n"
    b"    do: :gen_statem.start_link({:local, __MODULE__}, __MODULE__, opts, [])\n"
    b"\n"
    b"  def say(server \\\\ __MODULE__, text), do: :gen_statem.cast(server, {:message, text})\n"
    b"\n"
    b"  def ping(server \\\\ __MODULE__), do: :gen_statem.call(server, :ping, 50_000)\n"
    b"\n"
    b"  def init(_opts), do: {:ok, :awake, %{}}\n"
    b"\n"
    b"  def callback_mode, do: :handle_event_function\n"
    b"\n"
    b"  def handle_event(:cast, {:message, text}, _state, data) do\n"
    b"    {:keep_state_and_data, data}\n"
    b"  end\n"
    b"\n"
    b"  def handle_event(_type, _content, _state, data) do\n"
    b"    {:keep_state_and_data, data}\n"
    b"  end\n"
    b"end\n"
)

CLIENT_EX = (
    b"defmodule Demo.Client do\n"
    b"  alias Demo.Store\n"
    b"\n"
    b"  def ask(msg), do: GenServer.call(Demo.Store, msg)\n"
    b"\n"
    b"  def ask2(msg), do: GenServer.call(Store, msg)\n"
    b"\n"
    b"  def poke(x), do: :gen_statem.cast(Demo.Life, x)\n"
    b"end\n"
)

PLAIN_EX = (
    # same-module receiver + existing callback, but NO behaviour marker:
    # nothing to attribute the opaque-receiver dispatch to -> no synthesis.
    b"defmodule Demo.Plain do\n"
    b"  def go(server \\\\ __MODULE__, msg), do: GenServer.call(server, msg)\n"
    b"\n"
    b"  def handle_call(_msg, _from, state), do: {:reply, :ok, state}\n"
    b"end\n"
)

FILES = {
    "lib/demo/store.ex": STORE_EX,
    "lib/demo/relay.ex": RELAY_EX,
    "lib/demo/life.ex": LIFE_EX,
    "lib/demo/client.ex": CLIENT_EX,
    "lib/demo/plain.ex": PLAIN_EX,
}


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "genx"
    for rel, data in FILES.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    r = activate_repo(root, state_dir=tmp_path / "genx-state")
    index_repo(root, r.graph)
    return r


def _extract(source: bytes):
    pack = get_pack("elixir")
    return pack.extract(pack.parse(source), source)


def _slice(source: bytes, hit) -> bytes:
    return source[hit["start_byte"] : hit["end_byte"]]


# --- the bug: impact(handle_call) is empty ----------------------------------


def test_impact_store_handle_call_reports_api_callers(repo):
    layers = impact(repo, "Demo.Store/handle_call/3", 3)
    assert layers, "layer 1 must contain the GenServer.call API functions"
    assert set(layers[0]) == {
        "Demo.Store/query/3",
        "Demo.Store/write/3",
        "Demo.Store/transaction/2",
        "Demo.Store/migrate/1",
        "Demo.Store/backup/2",
    }


def test_impact_relay_handle_call_reports_callers(repo):
    layers = impact(repo, "Demo.Relay/handle_call/3", 1)
    assert set(layers[0]) == {"Demo.Relay/connected?/1", "Demo.Relay/deliver/2"}


def test_impact_statem_handle_event_reports_cast_callers(repo):
    layers = impact(repo, "Demo.Life/handle_event/4", 1)
    assert set(layers[0]) == {"Demo.Life/say/2", "Demo.Life/ping/1"}


# --- the rest of the callback surface ----------------------------------------


def test_impact_init_reports_start_link(repo):
    assert set(impact(repo, "Demo.Store/init/1", 1)[0]) == {"Demo.Store/start_link/1"}
    assert set(impact(repo, "Demo.Life/init/1", 1)[0]) == {"Demo.Life/start_link/1"}


def test_impact_cast_and_terminate(repo):
    assert set(impact(repo, "Demo.Relay/handle_cast/2", 1)[0]) == {"Demo.Relay/notify/2"}
    assert set(impact(repo, "Demo.Relay/terminate/2", 1)[0]) == {"Demo.Relay/shutdown/2"}


def test_uses_positions_are_the_dispatch_sites(repo):
    hits = [h for h in uses(repo, "Demo.Store/handle_call/3")
            if h["in_symbol"] != "Demo.Store/handle_call/3"]
    assert {h["in_symbol"] for h in hits} == {
        "Demo.Store/query/3",
        "Demo.Store/write/3",
        "Demo.Store/transaction/2",
        "Demo.Store/migrate/1",
        "Demo.Store/backup/2",
    }
    assert all(_slice(STORE_EX, h).startswith(b"GenServer.call(") for h in hits)


def test_handle_info_has_no_fabricated_callers(repo):
    # no sound static sender exists; the honest answer stays empty
    assert uses(repo, "Demo.Store/handle_info/2") == []
    assert impact(repo, "Demo.Store/handle_info/2", 3) == []


# --- refusals: nothing is invented -------------------------------------------


def test_cross_module_receiver_not_synthesized(repo):
    # Demo.Client asks Demo.Store through a syntactic FOREIGN receiver: the
    # normal GenServer.call ref stays unresolved; no edge into handle_call.
    hits = {h["in_symbol"] for h in uses(repo, "Demo.Store/handle_call/3")}
    assert "Demo.Client/ask/1" not in hits
    assert "Demo.Client/ask2/1" not in hits
    ev = {h["in_symbol"] for h in uses(repo, "Demo.Life/handle_event/4")}
    assert "Demo.Client/poke/1" not in ev


def test_no_marker_no_synthesis(repo):
    assert impact(repo, "Demo.Plain/handle_call/3", 3) == []


def test_missing_callback_emits_no_ref(repo):
    # Demo.Life defines handle_event/4 but no handle_event_call/5: a synthetic
    # ref that could never resolve must not be emitted (diagnostics noise).
    for src in (LIFE_EX, STORE_EX, RELAY_EX):
        _, refs, _ = _extract(src)
        targets = {r.target_name for r in refs}
        assert "Demo__Life/handle_event_call/5" not in targets
        assert "Demo__Store/handle_info/2" not in targets
        assert "Demo__Relay/handle_info/2" not in targets


# --- extraction shape ----------------------------------------------------------


def test_synthesized_ref_target_encoding_and_site():
    _, refs, _ = _extract(STORE_EX)
    q = STORE_EX.index(b"GenServer.call(server, {:query")
    syn = [r for r in refs
           if r.target_name == "Demo__Store/handle_call/3" and r.start_byte == q]
    assert len(syn) == 1  # dedup: one ref per (site, callback)
    assert syn[0].kind == "call"
    assert syn[0].in_symbol == "Demo.Store/query/3"
    from zhao.packs.elixir import _walk
    r = _walk(get_pack("elixir").parse(STORE_EX))
    sites = [i for (sb, _eb, i) in r.sites
             if sb == q and "Demo__Store/handle_call/3" in i.names]
    assert len(sites) == 1
    imp = sites[0]
    assert imp.module == "Demo.Store"
    assert imp.source_names == [LOCAL_HOP + "Demo.Store/handle_call/3"]


def test_single_segment_resolves(tmp_path):
    root = tmp_path / "solo"
    root.mkdir()
    data = (
        b"defmodule Solo do\n"
        b"  use GenServer\n"
        b"  def go(x), do: GenServer.call(__MODULE__, x)\n"
        b"  def handle_call(_m, _f, s), do: {:reply, :ok, s}\n"
        b"end\n"
    )
    (root / "solo.ex").write_bytes(data)
    r = activate_repo(root, state_dir=tmp_path / "solo-state")
    index_repo(root, r.graph)
    layers = impact(r, "Solo/handle_call/3", 1)
    assert layers and set(layers[0]) == {"Solo/go/1"}


def test_marker_order_and_nested_scoping():
    # `use GenServer` AFTER the API def still marks the module (the marker
    # set is final at the synthesis pass); a nested module WITHOUT its own
    # marker does not license opaque-receiver dispatch.
    src = (
        b"defmodule Demo.Outer do\n"
        b"  def go(srv, x), do: GenServer.call(srv, x)\n"
        b"  def handle_call(_m, _f, s), do: {:reply, :ok, s}\n"
        b"  defmodule Inner do\n"
        b"    def go(srv, x), do: GenServer.call(srv, x)\n"
        b"    def handle_call(_m, _f, s), do: {:reply, :ok, s}\n"
        b"  end\n"
        b"  use GenServer\n"
        b"end\n"
    )
    _, refs, _ = _extract(src)
    targets = {(r.target_name, r.in_symbol) for r in refs}
    assert ("Demo__Outer/handle_call/3", "Demo.Outer/go/2") in targets
    # Inner has no marker: its own clause-head ref exists, no dispatch ref
    assert ("Demo__Outer__Inner/handle_call/3", "Demo.Outer.Inner/go/2") not in targets


def test_self_receiver_needs_no_marker():
    # an explicit __MODULE__ receiver proves the module serves the API even
    # without a use/@behaviour directive (the callback symbol must still exist)
    src = (
        b"defmodule Demo.Self do\n"
        b"  def go(x), do: GenServer.call(__MODULE__, x)\n"
        b"  def handle_call(_m, _f, s), do: {:reply, :ok, s}\n"
        b"end\n"
    )
    _, refs, _ = _extract(src)
    assert ("Demo__Self/handle_call/3", "Demo.Self/go/1") in {
        (r.target_name, r.in_symbol) for r in refs
    }
    src2 = (
        b"defmodule Demo.Nope do\n"
        b"  def go(x), do: GenServer.call(__MODULE__, x)\n"
        b"end\n"
    )
    _, refs2, _ = _extract(src2)
    assert all(r.target_name != "Demo__Nope/handle_call/3" for r in refs2)


def test_piped_and_multi_arity_receivers():
    # arity variants all dispatch to handle_call/3; a syntactically foreign
    # receiver (alias resolving elsewhere) is refused.
    src = (
        b"defmodule Demo.Mix do\n"
        b"  use GenServer\n"
        b"  alias Demo.Store\n"
        b"  def a(x), do: x |> GenServer.call(:q)\n"
        b"  def b(s, x), do: GenServer.call(s, x, 5_000)\n"
        b"  def c(x), do: GenServer.call(Store, x)\n"
        b"  def handle_call(_m, _f, s), do: {:reply, :ok, s}\n"
        b"end\n"
    )
    _, refs, _ = _extract(src)
    by_enc = {r.in_symbol for r in refs
              if r.target_name == "Demo__Mix/handle_call/3"
              and r.in_symbol != "Demo.Mix/handle_call/3"}  # clause heads are their own refs
    assert by_enc == {"Demo.Mix/a/1", "Demo.Mix/b/2"}
