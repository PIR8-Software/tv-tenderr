package com.movieswipe

internal class DeferredActions<T>(private val now: () -> Long) {
    class Action<T>(val key: String, val value: T)

    private val pending = mutableListOf<Action<T>>()
    private val inFlight = mutableMapOf<String, Action<T>>()
    val head: Action<T>? get() = pending.firstOrNull()
    var deadline = 0L
        private set

    fun enqueue(key: String, value: T): Boolean {
        if (key in inFlight || pending.any { it.key == key }) return false
        if (pending.isEmpty()) deadline = now() + 10_000L
        pending.add(Action(key, value))
        return true
    }

    fun undo(action: Action<T>): Boolean {
        if (head !== action || now() >= deadline) return false
        removeHead()
        return true
    }

    fun takeDue(): Action<T>? {
        val action = head ?: return null
        if (now() < deadline) return null
        removeHead()
        inFlight[action.key] = action
        return action
    }

    fun finish(action: Action<T>) {
        if (inFlight[action.key] === action) inFlight.remove(action.key)
    }

    private fun removeHead() {
        pending.removeAt(0)
        deadline = if (pending.isEmpty()) 0L else now() + 10_000L
    }
}
