package main

type RateCard struct {
	Base    int
	PerUnit int
}

func ShippingFee(units int) int { return units * 5 }
