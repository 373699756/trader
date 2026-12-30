"""V5 diagnostics share one schedule across both production strategies."""

MAX_TRA_EPOCHS = 100


def TraCheckpointEpochs(epochs: int) -> tuple[int, ...]:
    """Include every sixth epoch and the final model exactly once."""
    if type(epochs) is not int or not 1 <= epochs <= MAX_TRA_EPOCHS:
        raise ValueError("tra_checkpoint_epochs_invalid")
    return (*range(6, epochs, 6), epochs)


MAX_TRA_CHECKPOINTS = len(TraCheckpointEpochs(MAX_TRA_EPOCHS))
