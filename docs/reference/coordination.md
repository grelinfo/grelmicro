# Coordination

- **Start here**: [Coordination guide](../coordination/index.md)
- **Common recipes**: [`Lock`](../coordination/lock.md), [`ReadWriteLock`](../coordination/read-write-lock.md), [`Semaphore`](../coordination/semaphore.md), [`TaskLock`](../coordination/task-lock.md), [`LeaderElection`](../coordination/leader-election.md)
- **Backends**: [backend selection](../coordination/index.md#backends)

::: grelmicro.coordination
    options:
      show_submodules: true
      members:
        - Coordination
        - Lock
        - ReadWriteLock
        - ReadWriteLockConfig
        - ReadGuard
        - Semaphore
        - SemaphoreConfig
        - SemaphorePermit
        - WriteGuard
        - TaskLock
        - LeaderElection
        - LeaderElectionConfig
        - LeaderElectionBackend
        - LockBackend
        - ReadWriteLockBackend
        - SemaphoreBackend
        - JobBackend
        - ReadWriteLockState
        - WriteGrant
        - LeaderRecord
        - CoordinationError
