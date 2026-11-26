"""Shared Elixir corpus bytes for the pack tests (bug f6fc93e).

Mirrors the verified mirai-agent-redux shapes: grouped aliases, default
args, multi-clause defp with guards, captures, __MODULE__-free externals,
dynamic dispatch. NB: Python bytes literals need \\\\ to produce the two
backslashes of an Elixir default argument.
"""

HELPER_EX = (
    b"defmodule Helper do\n"
    b"  @multiplier 2\n"
    b'  @doc "docs only"\n'
    b"  @spec double(integer()) :: integer()\n"
    b"\n"
    b"  def double(x), do: x * @multiplier\n"
    b"\n"
    b"  def apply_twice(x, y \\\\ 0), do: double(double(x)) + y\n"
    b"\n"
    b"  defp normalize(v) when is_integer(v), do: {:ok, v}\n"
    b"  defp normalize(_), do: {:error, :bad}\n"
    b"\n"
    b"  def capture_check, do: &double/1\n"
    b"end\n"
)

APP_EX = (
    b"defmodule App do\n"
    b"  alias Helper\n"
    b"  alias Helper.{Sub, Deeper.Nest}\n"
    b"  use GenServer\n"
    b"  require Logger\n"
    b"\n"
    b"  def run(x) do\n"
    b"    Helper.double(x)\n"
    b"    Helper.apply_twice(x)\n"
    b"    App.run(x)\n"
    b"    :gen_statem.call(x)\n"
    b"    GenServer.start_link(x)\n"
    b"    double(x)\n"
    b"  end\n"
    b"\n"
    b"  def dyn(f), do: f.stat(x)\n"
    b"\n"
    b"  def ident(x), do: __MODULE__\n"
    b"end\n"
)

ELIXIR_SOURCES = {"helper.ex": HELPER_EX, "app.ex": APP_EX}
