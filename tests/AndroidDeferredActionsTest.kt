package com.movieswipe

private class Fixture {
    var time = 0L
    val actions = DeferredActions<() -> Unit> { time }
    val sent = mutableListOf<String>()

    fun enqueue(key: String, label: String = key): Boolean = actions.enqueue(key) { sent.add(label) }

    fun tick(): DeferredActions.Action<() -> Unit>? = actions.takeDue()?.also { it.value() }
}

private fun historyAndRecreationKeepTheOriginalDeadline() {
    val f = Fixture()
    check(f.enqueue("movie:1"))
    val original = f.actions
    f.time = 4_000
    check(f.tick() == null)
    val retained = original
    check(retained.deadline == 10_000L)
    f.time = 10_000
    retained.takeDue()?.value?.invoke()
    check(f.sent == listOf("movie:1"))
    check(original.takeDue() == null)
    check(retained.takeDue() == null)
}

private fun undoNeverSendsAndAStaleUndoCannotCancelANewAction() {
    val f = Fixture()
    check(f.enqueue("show:1", "cancelled clean"))
    val cancelled = checkNotNull(f.actions.head)
    f.time = 9_999
    check(f.actions.undo(cancelled))
    f.time = 20_000
    check(f.tick() == null)
    check(f.sent.isEmpty())
    check(f.enqueue("show:1", "new decision"))
    check(!f.actions.undo(cancelled))
    f.time = 30_000
    check(f.tick() != null)
    check(f.sent == listOf("new decision"))
}

private fun repeatedTargetsAreDeduplicatedAndDistinctActionsKeepTheirWindows() {
    val f = Fixture()
    check(f.enqueue("movie:1"))
    check(!f.enqueue("movie:1", "duplicate"))
    f.time = 4_000
    check(f.enqueue("show:1"))
    f.time = 10_000
    val first = checkNotNull(f.tick())
    check(!f.enqueue("movie:1", "in-flight duplicate"))
    check(f.actions.deadline == 20_000L)
    f.time = 19_999
    check(f.tick() == null)
    check(f.actions.undo(checkNotNull(f.actions.head)))
    f.actions.finish(first)
    check(f.enqueue("movie:1", "new movie decision"))
    f.time = 29_999
    val second = checkNotNull(f.tick())
    f.actions.finish(first)
    check(!f.enqueue("movie:1", "duplicate after stale completion"))
    f.actions.finish(second)
    check(f.sent == listOf("movie:1", "new movie decision"))
}

private fun expiredUndoCannotCancelTheNextAction() {
    val f = Fixture()
    check(f.enqueue("movie:1"))
    val first = checkNotNull(f.actions.head)
    check(f.enqueue("movie:2"))
    f.time = 10_000
    check(!f.actions.undo(first))
    check(f.tick() === first)
    check(!f.actions.undo(first))
    f.time = 20_000
    check(f.tick() != null)
    check(f.sent == listOf("movie:1", "movie:2"))
}

fun main() {
    historyAndRecreationKeepTheOriginalDeadline()
    undoNeverSendsAndAStaleUndoCannotCancelANewAction()
    repeatedTargetsAreDeduplicatedAndDistinctActionsKeepTheirWindows()
    expiredUndoCannotCancelTheNextAction()
    println("Deferred action regression tests passed")
}
