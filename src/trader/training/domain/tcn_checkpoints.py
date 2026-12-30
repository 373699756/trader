"""V5 diagnostics share one schedule across both production strategies."""

MAX_TCN_EPOCHS = 100


def TcnCheckpointEpochs(epochs: int) -> tuple[int, ...]:
    """Include every sixth epoch and the final model exactly once."""
    if type(epochs) is not int or not 1 <= epochs <= MAX_TCN_EPOCHS:
        raise ValueError("tcn_checkpoint_epochs_invalid")
    return (*range(6, epochs, 6), epochs)


MAX_TCN_CHECKPOINTS = len(TcnCheckpointEpochs(MAX_TCN_EPOCHS))
