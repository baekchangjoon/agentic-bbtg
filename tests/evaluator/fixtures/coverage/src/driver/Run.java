package driver;

import fixture.A;
import fixture.B;

/** Runs the fixture classes the way a test case would: "one" touches only A, "two" touches A and part of B, "none" nothing. */
public class Run {
    public static void main(String[] arguments) {
        if (arguments[0].equals("one")) {
            new A().first(2);
        } else if (arguments[0].equals("two")) {
            new A().second(1);
            new B().one();
            new B().two(3);
        }
    }
}
